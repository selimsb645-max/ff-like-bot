"""UDP capability test for GitHub-hosted runners."""
import socket, struct, time, datetime, os

q = struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0)
for part in b"example.com".split(b"."):
    q += bytes([len(part)]) + part
q += b"\x00" + struct.pack(">HH", 1, 1)

lines = [f"UDP TEST {datetime.datetime.utcnow().isoformat()}Z",
         f"runner os={os.uname().sysname} {os.uname().release}"]

def trial(mode, host):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(6)
    try:
        t = time.time()
        if mode == "connected":
            s.connect((host, 53)); s.send(q)
        else:
            s.sendto(q, (host, 53))
        d = s.recv(2048)
        return f"{mode} {host}:53 -> REPLY {len(d)}B in {time.time()-t:.2f}s"
    except Exception as e:
        return f"{mode} {host}:53 -> {type(e).__name__}: {e}"
    finally:
        s.close()

for mode in ("sendto", "connected"):
    for host in ("8.8.8.8", "1.1.1.1"):
        lines.append(trial(mode, host))

verdict = ("UDP-RECEIVE-OK" if any("REPLY" in l for l in lines)
           else "UDP-RECEIVE-BLOCKED")
lines.append(f"VERDICT: {verdict}")
out = "\n".join(lines) + "\n"
print(out)
open("udp-test-result.txt", "w").write(out)
