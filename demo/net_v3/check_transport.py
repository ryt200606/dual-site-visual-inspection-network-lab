"""Exercise actual TLS, commit acknowledgement and replay on disposable local databases."""
import argparse
import http.client
import json
import multiprocessing
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import quality


def legacy_sender(db,cert,port):
    connection=quality.MetadataConnection
    quality.MetadataConnection=lambda host,source,tls,token: connection(host,source,tls,token,port)
    quality.metadata_worker(db,"127.0.0.1",None,"experiment",ssl.create_default_context(cafile=str(cert)),
                            quality.MetadataScheduler(db))


def check(out):
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        cert, key = folder / "tls.crt", folder / "tls.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(cert)], capture_output=True, check=True, timeout=10)
        db = folder / "archive.sqlite"
        quality.init_db(db)
        server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_tls.load_cert_chain(cert, key)
        actual=quality.archive_handler(db,8443,"experiment")
        compatibility={"active":False,"unsupported":0,"legacy":0}
        def handler(req,route,query):
            if compatibility["active"]:
                if route=="/v3/records":
                    compatibility["unsupported"]+=1
                    req.body(8*4096)
                    req.send({"error":"unknown endpoint"},404)
                    return
                if route=="/v1/records": compatibility["legacy"]+=1
            return actual(req,route,query)
        server = quality.listener("127.0.0.1", 0, handler, server_tls)
        connections = []
        accept = server.get_request

        def counted():
            sock, addr = accept()
            connections.append(addr)
            return sock, addr

        server.get_request = counted
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = quality.MetadataConnection("127.0.0.1", None, ssl.create_default_context(cafile=str(cert)),
                                            "experiment", server.server_port)
        payloads = []
        for seq in range(1, 12):
            item = {"site": "B", "camera": "C1", "batch": "tls-smoke", "seq": seq, "verdict": "OK", "sha256": None}
            payloads.append(({"metadata": json.dumps(item), "id": quality.record_id(item)}, None, None, None))
        try:
            client.send(payloads[:1], "persistent")
            client.send(payloads[1:2], "persistent")
            client.send(payloads[2:10], "batch")
            assert len(connections) == 1, "TLS connection not reused"
            with quality.db(db) as conn:
                conn.execute("INSERT INTO response_faults(id,part,armed_at) VALUES(?,?,0)", (payloads[10][0]["id"], "metadata"))
            try:
                client.send(payloads[10:], "batch")
            except (OSError, http.client.HTTPException):
                client.close()
            else:
                raise AssertionError("lost-ACK injection did not interrupt client")
            client.send(payloads[10:], "batch")
            with quality.db(db) as conn:
                total = conn.execute("SELECT count(*) FROM records").fetchone()[0]
            assert total == 11 and len(connections) == 2
            result = {"measurement": "localhost actual TLS and SQLite; synthetic network-independent control",
                      "pass": True, "first_two_single_and_one_eight_record_batch_connections": 1,
                      "connections_including_reconnect": len(connections), "stored_unique": total,
                      "lost_ack_replayed_once": True}
            compatibility["active"]=True
            edge=folder/"edge.sqlite"
            quality.init_db(edge,edge=True)
            edge.with_suffix(".transport.json").write_text('{"mode":"batch"}')
            with quality.db(edge) as conn:
                for seq in (1,2,3):
                    quality.store_metadata(conn,{"site":"B","camera":"C1","batch":"legacy-compat","seq":seq,
                                                "verdict":"OK","sha256":None})
            proc=multiprocessing.get_context("spawn").Process(target=legacy_sender,args=(edge,cert,server.server_port))
            proc.start()
            try:
                end=time.monotonic()+10
                while time.monotonic()<end:
                    with quality.db(edge) as conn:
                        acked=conn.execute("SELECT count(metadata_ack) FROM records").fetchone()[0]
                    if acked==3: break
                    time.sleep(.05)
                assert acked==3 and compatibility["unsupported"]==1 and compatibility["legacy"]==3
            finally:
                proc.terminate()
                proc.join(3)
                if proc.is_alive():
                    proc.kill()
                    proc.join(2)
            result["fallback"]={"unsupported_batch_requests":compatibility["unsupported"],"v1_durable_acks":acked}
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, indent=2) + "\n")
        finally:
            client.close()
            server.shutdown()
            server.server_close()
            thread.join(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    check(parser.parse_args().out)
