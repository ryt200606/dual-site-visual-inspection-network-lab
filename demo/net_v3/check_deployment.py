"""Check atomic source publication and old-ledger migration on disposable guest-layout directories."""
import argparse
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

from deploy_guest import FILES, deploy

OPS=Path(__file__).resolve().parents[1]/"operations"
sys.path.insert(0,str(OPS))
from store import bootstrap_fence


def regression(out):
    with tempfile.TemporaryDirectory() as temporary:
        work=Path(temporary)
        stage=work/"upload"
        app=work/"opt"/"mvq"
        active=app/"operations"
        db=work/"primary"/"orders.sqlite"
        fence=work/"backup"/"authority.sqlite"
        stage.mkdir()
        active.mkdir(parents=True)
        for name in FILES:
            if name=="verify.json": (stage/name).write_text('{"verifiers":{}}')
            else: shutil.copyfile(OPS/name,stage/name)
        for name in ("service.py","store.py","actions.py"):
            (active/name).write_text("# retained pre-upgrade version\n")
        bootstrap_fence(fence,"primary",db)
        with sqlite3.connect(fence) as conn:
            for name in ("recovery_events","recovery_streams","recovery_meta"):
                conn.execute("DROP TABLE "+name)
        first=deploy(stage,app,db,fence)
        assert first["before"]["journal_present"] is False and first["after"]["journal_present"] is True
        snap=Path(first["pre_upgrade_copy"])
        assert (snap/"service.py").read_text()=="# retained pre-upgrade version\n"
        assert (snap/"authority.sqlite").is_file() and (snap/"hq.sqlite").is_file()
        assert active.is_symlink() and (active/"reconcile.py").is_file()
        second=deploy(stage,app,db,fence)
        assert second["release"]==first["release"] and second["pre_upgrade_copy"] is None
        # An inconsistent authority is never used to initialize a new recovery journal.
        with sqlite3.connect(fence) as conn:
            conn.execute("UPDATE authority SET n=n+1")
        try:
            deploy(stage,app,db,fence)
        except RuntimeError as exc:
            assert "complete current authority" in str(exc)
        else:
            raise AssertionError("incomplete primary was accepted")
    result={"pass":True,"scope":"disposable SQLite and release directories; operational source modules",
            "old_source_retained":True,"paired_snapshot_verified":True,"journal_enabled":True,
            "repeat_does_not_create_new_backup":True,"divergent_authority_refused":True}
    if out:
        out.parent.mkdir(parents=True,exist_ok=True)
        out.write_text(json.dumps(result,indent=2)+"\n")
    print(json.dumps(result))


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--out",type=Path)
    regression(p.parse_args().out)
