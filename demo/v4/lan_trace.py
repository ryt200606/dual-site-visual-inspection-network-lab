"""Offline check of the archived V4Field1 VRRP observations. No live capture."""
from collections import Counter
from pathlib import Path
import json
from socket import inet_aton
from struct import unpack_from

LAN = Path(__file__).resolve().parents[1] / "evidence/v4/modules/V4Field1/lan"
USER, EDGE, VIP = map(inet_aton, ("10.20.40.10", "10.20.20.10", "10.20.40.1"))
VMAC = bytes.fromhex("00005e000128")


def check(value, detail):
    if not value:
        raise ValueError(detail)


def frames(path):
    """Classic little-endian Ethernet PCAP. Ignore kernel wall-clock timestamps."""
    data = path.read_bytes()
    check(data[:8].hex() == "d4c3b2a102000400" and len(data) >= 24
          and unpack_from("<I", data, 20)[0] == 1, f"unexpected header: {path.name}")
    offset = 24
    while offset < len(data):
        check(offset + 16 <= len(data), "incomplete record header")
        size, wire = unpack_from("<II", data, offset + 8)
        offset += 16
        check(14 <= size <= wire and offset + size <= len(data), "incomplete capture")
        yield data[offset:offset+size]
        offset += size


def read_port(name, folder):
    seen, syn, reply, adverts, arp = Counter(), [], [], [], []
    for index, frame in enumerate(frames(folder / f"mvq-{name}.pcap"), 1):
        dst, src, kind = frame[:6], frame[6:12], frame[12:14]
        if kind == b"\x08\x06" and frame[14:22].hex() == "0001080006040001":
            if frame[28:32] == frame[38:42] == VIP:
                check(src == frame[22:28] == VMAC and dst == b"\xff"*6, "unexpected ARP")
                arp.append(index)
        if kind != b"\x08\x00":
            continue
        check(len(frame) >= 34 and frame[14] >> 4 == 4, "short IPv4 header")
        ip_src, ip_dst = frame[26:30], frame[30:34]
        segment = frame[14 + 4 * (frame[14] & 15):]
        if frame[23] == 112:
            check(src == VMAC and segment[:2] == b"\x31\x28" and segment[8:12] == VIP
                  and ip_dst == inet_aton("224.0.0.18") and frame[22] == 255, "VRRP group")
            adverts.append((index, ip_src[-1]))
        if frame[23] != 6 or (ip_src, ip_dst) not in ((USER, EDGE), (EDGE, USER)):
            continue
        check(len(segment) >= 20, "short TCP header")
        sport, dport, seq, ack = unpack_from("!HHII", segment)
        outgoing = ip_src == USER
        if (dport if outgoing else sport) != 8447:
            continue
        seen[frame] += 1  # compare captured bytes, not the ordering of simultaneous frames
        if outgoing and (segment[13] & 0x12) == 0x02:
            syn.append((index, sport, seq, dst))
        if not outgoing and (segment[13] & 0x12) == 0x12:
            reply.append((index, dport, ack, src))
    check([(p, (s+1) % 2**32) for _, p, s, _ in syn] ==
          [(p, a) for _, p, a, _ in reply], "SYN/SYN-ACK pairs")
    return seen, syn, reply, adverts, arp


def verify(folder=LAN):
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    check(summary["matrix"]["operator.local"]["code"] == 200, "baseline request")
    probes = summary["probes"]
    check(len(probes) == 15 and all(p["code"] == 200 and p["curl_exit"] == 0 for p in probes),
          "HTTPS probes")
    check(summary["first_success_with_secondary_master_s"] == probes[-1]["after_s"] == 3.1475,
          "monotonic probe time")
    for phase, role in (("before", "Backup"), ("after_primary_failure", "Master"), ("restored", "Backup")):
        check(summary[phase] == {"mvq-gw1": ["Master"]*2, "mvq-gw2": [role]*2}, phase)
    frames_op, syn, replies, ads, arp = read_port("operator-eth0", folder)
    first = read_port("gw1-user0", folder)
    second = read_port("gw2-user0", folder)
    check(not first[0] and first[3] and all(ip == 2 for _, ip in first[3]), "gateway 1")
    check(frames_op == second[0] and sum(frames_op.values()) == 289, "gateway 2 data")
    check(len(syn) == 16 and len({s[1] for s in syn}) == 16, "connection count")
    initial = syn[0][3]
    check(initial != VMAC and [s[3] for s in syn] == [initial]*15 + [VMAC]
          and all(x[3] == initial for x in replies), "Ethernet endpoints")
    check([ip for _, ip in ads] == [2, 2, 3] + [2]*5 and len(arp) == 1
          and syn[-2][0] < ads[2][0] < arp[0] < syn[-1][0] < ads[3][0], "advertisement order")
    return dict(user_8447_syn=[len(syn), len(first[1]), len(second[1])],
                user_8447_frames=[sum(x.values()) for x in (frames_op, first[0], second[0])],
                order=["operator", "gw1", "gw2"], initial_destination=initial.hex(":"),
                final_destination=VMAC.hex(":"), first_last_ports=[syn[0][1], syn[-1][1]],
                gw2_advert_frame=ads[2][0], gratuitous_arp_frame=arp[0], final_syn_frame=syn[-1][0],
                probe_count=len(probes), final_probe_elapsed_s=probes[-1]["after_s"],
                forwarding_migration_proven=False)


if __name__ == "__main__":
    print(json.dumps(verify(), indent=2))
