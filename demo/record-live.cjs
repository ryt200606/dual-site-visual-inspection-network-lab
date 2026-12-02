/* Record a continuous, headless browser view of a real lab run. */
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn, spawnSync } = require('node:child_process');
const { chromium } = require(process.env.MVQ_PLAYWRIGHT || 'playwright');

const split = process.argv[2] === '--split';
const runId = split ? process.argv[3] : null;
const batch = split ? `${runId}-show-1` : process.argv[2];
const output = path.resolve((split ? process.argv[4] : process.argv[3]) || path.join(__dirname, '..', '答辩',
    split ? '广域网分流与恢复_连续实测.mp4' : '实测现场连续录像.mp4'));
const ffmpeg = process.env.MVQ_FFMPEG || 'ffmpeg';
const width = split ? 1600 : 1440;
const height = split ? 1040 : 900;

function readPowerSamples(file) {
    const raw = fs.readFileSync(file, 'utf8');
    return raw.slice(0, raw.lastIndexOf('\n')).trim().split(/\r?\n/).filter(Boolean).map(line => JSON.parse(line));
}

async function verifyPowerWindow(file, started, ended, evidence) {
    let samples = readPowerSamples(file);
    for (let attempt = 0; samples.at(-1)?.at < ended && attempt < 12; attempt++) {
        await new Promise(resolve => setTimeout(resolve, 500));
        samples = readPowerSamples(file);
    }
    const begin = samples.findLastIndex(sample => sample.at <= started);
    const finish = samples.findIndex(sample => sample.at >= ended);
    if (begin < 0 || finish < begin) throw Error('Power samples do not bracket the complete recording.');
    const window = samples.slice(begin, finish + 1);
    const maxGap = Math.max(0, ...window.slice(1).map((sample, i) => sample.at - window[i].at));
    const best = 'ded574b5-45a0-4f42-8737-46345c09c238';
    const pass = maxGap <= 3 && window.every(sample => sample.valid && sample.ac === 1
        && sample.effective === best && sample.configured_ac === best);
    fs.writeFileSync(path.join(evidence, 'video-power-coverage.json'), JSON.stringify({
        source: path.relative(evidence, file), recording_begin: started, recording_end: ended,
        max_interval_s: maxGap, pass, samples: window,
    }, null, 2));
    if (!pass) throw Error('The recording includes an unverified power interval.');
}

async function recordSplit(page, temp) {
    if (!runId || !/^[A-Za-z0-9_-]{1,27}$/.test(runId)) throw new Error('Use a new 1–27 character run ID.');
    const evidence = path.join(__dirname, 'evidence', 'runs', runId);
    if (fs.existsSync(evidence)) throw new Error('Choose a fresh run ID to preserve the recorded experiment.');
    const onWindows = process.platform === 'win32';
    const command = onWindows ? 'wsl.exe' : 'bash';
    const args = [...(onWindows ? ['-d', 'Ubuntu-24.04', '--', 'bash'] : []),
        'lab.sh', 'record-split', '--run-id', runId];
    const driver = spawn(command, args, { cwd: __dirname, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
    let finished = false;
    let failure;
    let detail = '';
    driver.stdout.on('data', data => { detail = (detail + data).slice(-4096); });
    driver.stderr.on('data', data => { detail = (detail + data).slice(-4096); });
    driver.on('error', error => { failure = error; finished = true; });
    driver.on('close', code => {
        if (code !== 0) failure = new Error(`Demo driver exited ${code}: ${detail}`);
        finished = true;
    });
    const stages = new Map();
    const saveFrames = async () => {
        if (!fs.existsSync(evidence)) return;
        const measured = await page.evaluate(() => window.measuredFrames || []);
        if (measured.length) {
            const file = path.join(evidence, 'dashboard-samples.json');
            fs.writeFileSync(file + '.new', JSON.stringify(measured));
            fs.renameSync(file + '.new', file);
        }
    };
    let lastCheckpoint = 0;
    const capture = async (name, state) => {
        if (stages.has(name)) return;
        stages.set(name, { observed: new Date().toISOString(), ...state });
        await page.screenshot({ path: path.join(temp, name + '.png') });
        fs.copyFileSync(path.join(temp, name + '.png'), path.join(evidence, 'dashboard-' + name + '.png'));
        fs.writeFileSync(path.join(evidence, 'video-stages.json'), JSON.stringify(Object.fromEntries(stages), null, 2));
        await saveFrames();
    };
    const deadline = Date.now() + 240000;
    while (Date.now() < deadline) {
        if (failure) throw failure;
        const state = await page.evaluate(() => {
            const t = id => document.getElementById(id).textContent;
            return { path: t('active'), routes: t('business-routes'), phase: t('stage'), records: t('complete'),
                pending: t('pending'), images: t('images'), key: t('record-key'),
                sanA: document.querySelector('#sa span').textContent, sanB: document.querySelector('#sb span').textContent,
                edge: t('edge-ack'), hq: t('hq-seen'), branch: t('branch-seen'),
                clocksVisible: !document.getElementById('timing').hidden,
                overflow: document.documentElement.scrollWidth > innerWidth };
        });
        if (state.overflow) throw new Error('Dashboard overflows the recorded viewport.');
        if (Date.now() - lastCheckpoint > 6000) {
            await saveFrames();
            lastCheckpoint = Date.now();
        }
        if (state.path === 'A + B' && /判定 B.*查询 B.*图像 A/.test(state.routes)) await capture('split', state);
        if (stages.has('split') && /判定 —.*图像 —/.test(state.routes)) await capture('outage', state);
        if (stages.has('outage') && state.path === 'WAN B' && Number(state.pending) > 0) {
            await capture('recovery', state);
        }
        if (stages.has('recovery') && state.sanA === '路径失效' && state.sanB === 'I/O 就绪') {
            await capture('storage', state);
        }
        if (finished) {
            const resultFile = path.join(evidence, 'cases', 'show', 'attempt-01', 'result.json');
            const result = JSON.parse(fs.readFileSync(resultFile, 'utf8'));
            const complete = Number(state.records.replace(/,/g, '')) === result.records;
            const stamps = state.clocksVisible && [state.edge, state.hq, state.branch].every(x => /\d\d:\d\d/.test(x));
            if (result.pass && complete && Number(state.images) === result.hashes && state.pending === '0'
                && state.path === 'WAN A' && state.sanA === 'I/O 就绪' && state.sanB === 'I/O 就绪' && stamps) {
                await capture('complete', state);
                break;
            }
        }
        await page.waitForTimeout(400);
    }
    if (!stages.has('complete')) throw new Error('Final record counts and three timestamps were not observed.');
    const selected = page.locator('#record-list button[data-stage="complete"][aria-pressed="true"]');
    const retained = await selected.count() && await page.locator('#inspect-photo').isVisible()
        ? selected : page.locator('#record-list button[data-stage="complete"]').first();
    await retained.click({ timeout: 10000 });
    await page.locator('#inspect-photo').click({ timeout: 10000 });
    await page.waitForFunction(() => document.getElementById('inspector').open &&
        document.getElementById('inspector-sub').textContent.includes('KolektorSDD'));
    const source = await page.locator('#inspector-sub').textContent();
    const size = await page.locator('#sample-canvas').evaluate(canvas => [canvas.width, canvas.height]);
    await capture('original', { source, size });
    await page.waitForTimeout(3000);
    await page.locator('#view-defect').click();
    await page.waitForFunction(() => document.getElementById('view-defect').getAttribute('aria-pressed') === 'true');
    await capture('annotation', { source, caption: await page.locator('#inspect-caption').textContent() });
    await page.waitForTimeout(3000);
    await page.locator('#close-inspector').click();
    await page.evaluate(() => window.scrollTo(0, 0));
    for (const name of ['split', 'outage', 'recovery', 'storage', 'complete', 'original', 'annotation']) {
        if (!stages.has(name)) throw new Error('Missing measured dashboard stage: ' + name);
    }
    await saveFrames();
    await page.waitForTimeout(2200);
}

async function main() {
    if (!batch || !/^[A-Za-z0-9_-]+$/.test(batch)) throw new Error('Pass the exact live batch name.');
    const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'mvq-live-'));
    let browser;
    let published = false;
    try {
        browser = await chromium.launch({ headless: true, executablePath: process.env.MVQ_CHROMIUM });
        const power = process.env.MVQ_POWER_LOG;
        const captureStarted = Date.now() / 1000;
        if (split && power) {
            const last = readPowerSamples(power).at(-1);
            if (!last?.valid || Math.abs(captureStarted-last.at) > 3) throw Error('A current AC best-performance sample is required.');
        }
        const context = await browser.newContext({ viewport: { width, height }, recordVideo: { dir: temp, size: { width, height } } });
        const page = await context.newPage();
        page.on('pageerror', error => console.error('Dashboard error:', error.message));
        const host = new URL('http://127.0.0.1:8765/');
        host.searchParams.set('batch', batch);
        if (split) host.searchParams.set('capture', '1');
        // The dashboard applies its native batch filter to counters and events.
        await page.goto(host.href, { waitUntil: 'load', timeout: 10000 });
        await page.evaluate(({ showPartial, isSplit }) => {
            const records = document.getElementById('record-list');
            let selectedId;
            const chooseImage = new MutationObserver(() => {
                const waiting = showPartial && records.querySelector('button[data-stage="metadata_ready"]');
                const image = isSplit
                    ? document.querySelector('#preview img') && records.querySelector('button[aria-pressed="true"]')
                    : records.querySelector('button:not([data-stage="metadata_ready"])');
                const next = waiting || image;
                if (!next || selectedId === next.dataset.id) return;
                selectedId = next.dataset.id;
                next.click();
                if (!showPartial) chooseImage.disconnect();
            });
            chooseImage.observe(records, { childList: true });
        }, { showPartial: process.env.MVQ_SHOW_PARTIAL === '1', isSplit: split });
        await page.waitForFunction(() => ['WAN A', 'WAN B', 'A + B'].includes(document.getElementById('active').textContent), null, { timeout: 15000 });
        console.log(`READY ${batch}`);
        if (split) {
            await recordSplit(page, temp);
        } else if (process.env.MVQ_LIVE_SMOKE === '1') {
            await new Promise(resolve => setTimeout(resolve, 2000));
        } else {
            await page.waitForFunction(() => document.getElementById('events').textContent.includes('恢复 WAN A 和 SAN A'), null, { timeout: 150000 });
            await page.waitForFunction(() =>
                document.getElementById('active').textContent === 'WAN A' &&
                document.querySelector('#sa span').textContent === 'I/O 就绪' &&
                document.querySelector('#sb span').textContent === 'I/O 就绪', null, { timeout: 30000 });
            await new Promise(resolve => setTimeout(resolve, 3200));
        }
        const webm = await page.video().path();
        await context.close();
        if (split && power) {
            await verifyPowerWindow(power, captureStarted, Date.now() / 1000, path.join(__dirname, 'evidence', 'runs', runId));
        }
        fs.mkdirSync(path.dirname(output), { recursive: true });
        const result = spawnSync(ffmpeg, [
            '-hide_banner', '-loglevel', 'error', '-y', '-i', webm, '-an', '-c:v', 'libx264',
            '-preset', 'fast', '-crf', '18', '-pix_fmt', 'yuv420p', '-movflags', '+faststart',
            '-metadata', `comment=Continuous browser capture of live test batch ${batch}`, output,
        ], { encoding: 'utf8', windowsHide: true });
        if (result.error || result.status !== 0) throw result.error || new Error(result.stderr || 'FFmpeg failed.');
        published = true;
        console.log(output);
    } finally {
        if (browser) await browser.close();
        if (published) fs.rmSync(temp, { recursive: true, force: true });
        else console.error('Raw recording and captured frames retained at', temp);
    }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
