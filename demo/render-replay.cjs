/* Render measured dashboard snapshots with headless Chromium and FFmpeg. */
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { spawnSync } = require('node:child_process');

const lab = __dirname;
const input = path.resolve(process.argv[2] || path.join(lab, 'evidence', 'replay', 'MVQDemo', 'frames.json'));
const output = path.resolve(process.argv[3] || path.join(lab, '..', '答辩'));
const outputPrefix = process.argv[4] || '';
const ffmpeg = process.env.MVQ_FFMPEG || 'ffmpeg';
const { chromium } = require(process.env.MVQ_PLAYWRIGHT || 'playwright');
const width = 1920;
const height = 1080;

function loadRun() {
    const run = JSON.parse(fs.readFileSync(input, 'utf8'));
    if (!run.run_id || !run.batch || !run.images || !run.frames?.length) {
        throw new Error('Expected a measured capture with run_id, batch, images and frames.');
    }
    let lastTimestamp = 0;
    for (const frame of run.frames) {
        if (!frame.stage || !Number.isFinite(frame.captured_at) || frame.captured_at < lastTimestamp) {
            throw new Error('Capture frames need named stages and nondecreasing measured timestamps.');
        }
        lastTimestamp = frame.captured_at;
        frame.events = (frame.events || []).filter(event => event.batch === run.batch);
        for (const record of frame.recent || []) {
            if (!record.has_image) continue;
            const image = run.images[record.id];
            if (!/^data:image\/bmp;base64,/.test(image || '')) {
                throw new Error(`Measured image missing for ${record.id}`);
            }
            record.frame_url = image;
        }
    }
    return run;
}

async function main() {
    const run = loadRun();
    fs.mkdirSync(output, { recursive: true });
    const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'mvq-replay-'));
    let browser;
    try {
        browser = await chromium.launch({ headless: true, executablePath: process.env.MVQ_CHROMIUM });
        const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 1 });
        page.on('pageerror', error => console.error('Dashboard error:', error.message));
        const dashboard = pathToFileURL(path.join(lab, 'dashboard.html'));
        dashboard.searchParams.set('replay', '1');
        await page.goto(dashboard.href, { waitUntil: 'load' });
        const manifest = ['ffconcat version 1.0'];
        let finalFrame;
        for (const [index, frame] of run.frames.entries()) {
            await page.evaluate(frame => {
                window.renderMeasurement(frame);
                const records = document.getElementById('record-list');
                const waiting = records.querySelector('button[data-stage="metadata_ready"]');
                const image = records.querySelector('button:not([data-stage="metadata_ready"])');
                if (waiting && frame.wan_policy?.mode) waiting.click();
                else if (!document.querySelector('.preview img') && image) image.click();
            }, frame);
            await page.evaluate(async () => {
                await document.fonts.ready;
                await Promise.all(Array.from(document.images, image => image.decode()));
                if (document.documentElement.scrollHeight > window.innerHeight) {
                    throw new Error('Dashboard exceeds video viewport.');
                }
            });
            finalFrame = `stage-${String(index + 1).padStart(2, '0')}.png`;
            await page.screenshot({ path: path.join(temp, finalFrame) });
            const nextTimestamp = run.frames[index + 1]?.captured_at;
            const holdSeconds = nextTimestamp == null ? 7 : Math.min(9, Math.max(5, nextTimestamp - frame.captured_at));
            manifest.push(`file '${finalFrame}'`, `duration ${holdSeconds.toFixed(3)}`);
        }
        manifest.push(`file '${finalFrame}'`);
        const list = path.join(temp, 'frames.ffconcat');
        fs.writeFileSync(list, manifest.join('\n') + '\n');
        const movie = path.join(output, outputPrefix + '实测答辩回放.mp4');
        const result = spawnSync(ffmpeg, [
            '-hide_banner', '-loglevel', 'error', '-y', '-f', 'concat', '-safe', '1', '-i', list,
            '-r', '30', '-an', '-c:v', 'libx264', '-preset', 'fast', '-crf', '17', '-pix_fmt', 'yuv420p',
            '-movflags', '+faststart', '-metadata', `comment=Measured snapshots from ${run.run_id}; display time compressed.`, movie,
        ], { encoding: 'utf8', windowsHide: true });
        if (result.error || result.status !== 0) {
            throw result.error || new Error(result.stderr || 'FFmpeg failed.');
        }
        const preview = path.join(output, outputPrefix + '实测仪表盘.png');
        fs.copyFileSync(path.join(temp, finalFrame), preview);
        console.log(`${run.run_id}: rendered ${run.frames.length} measured snapshots\n${movie}\n${preview}`);
    } finally {
        if (browser) await browser.close();
        fs.rmSync(temp, { recursive: true, force: true });
    }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
