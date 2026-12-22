#!/usr/bin/env python3
"""Load a stored task image from R2 into the sandbox's docker, checking every byte (the reverse of save_image.py).

    python3 load_image.py <plan.json> <workdir> [<url_dir>]

plan.json (written by cloud.mjs, holds short-lived presigned GET URLs; deleted afterwards):
    {"tag": "bench/<id>", "record_url": ..., "record_sha256": ...,
     "layers": {diff_id: {"gz_sha256": ..., "tar_bytes": N, "parts": [{"name", "sha256", "bytes", "url"}]}}}
Checks, in order: the image record's sha256; each part's sha256; each layer's gzip sha256; each layer's
uncompressed sha256 against its diff_id (which the image config names); then `docker load` and the image id
(sha256 of the config) against the record. Any mismatch stops with exit 2 and nothing is tagged.
Prints one line: LOAD {"image_id", "layers", "gz_bytes", "secs"}.
"""
import hashlib, io, json, os, re, shutil, subprocess, sys, tarfile, time, zlib

DOCKER = os.environ.get("DOCKER", "docker")


def fail(msg):
    print("LOAD " + json.dumps({"error": msg}), flush=True)
    sys.exit(2)


def fetch(url):
    return subprocess.Popen(["curl", "-sS", "--fail", "--retry", "3", "--retry-delay", "5", "--max-time", "3600", url],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


URL_DIR = None
_req = [0]


def get_url(part):
    """A part's presigned GET URL. With a url_dir, ask the driver for it just before use (`NEEDGET <n> <key>`, answered
    by writing <url_dir>/get-<n>), so a URL never has to outlive a slow load; otherwise use the plan's URL."""
    if not URL_DIR:
        return part["url"]
    _req[0] += 1
    n = _req[0]
    f = os.path.join(URL_DIR, f"get-{n}")
    print(f"NEEDGET {n} {part['key']}", flush=True)
    for _ in range(1200):
        if os.path.exists(f):
            u = open(f).read().strip()
            if re.search(r"X-Amz-Signature=[0-9a-f]{64}$", u):  # complete: the driver may still be writing it
                os.remove(f)
                return u
        time.sleep(0.5)
    raise OSError(f"no URL for {part['key']} after 600 s")


def local_chains():
    """Every leading diff_id chain of every image the daemon holds."""
    ids = subprocess.run([DOCKER, "images", "-aq", "--no-trunc"], capture_output=True, text=True).stdout.split()
    have = set()
    if ids:
        out = subprocess.run([DOCKER, "image", "inspect", "--format", "{{json .RootFS.Layers}}", *sorted(set(ids))],
                             capture_output=True, text=True).stdout
        for line in out.splitlines():
            ls = json.loads(line or "null") or []
            for k in range(len(ls)):
                have.add(tuple(ls[:k + 1]))
    return have


class LayerReader:
    """File-like: downloads a layer's parts in order, checks each part, gunzips, and hashes what it hands out."""

    def __init__(self, L, gz_total):
        self.L, self.gz_total = L, gz_total
        self.parts = list(L["parts"]); self.q = None; self.hp = None; self.pn = 0
        self.hg, self.ht, self.n = hashlib.sha256(), hashlib.sha256(), 0
        self.dec = zlib.decompressobj(31); self.buf = b""; self.err = None; self.done = False

    def _next_part(self):
        if self.q is not None:
            ok = self.q.wait() == 0 and self.hp.hexdigest() == self.part["sha256"] and self.pn == self.part["bytes"]
            if not ok and self.pn == 0 and self.tries < 3:  # nothing reached docker yet: fetch this part again
                self.tries += 1
                time.sleep(5 * self.tries)
                self.q = fetch(get_url(self.part)); self.hp = hashlib.sha256()
                return True
            if not ok:
                self.err = f"part {self.part['name']} sha256/size mismatch or download failed"
                raise OSError(self.err)
            self.gz_total[0] += self.pn
        if not self.parts:
            self.q = None; return False
        self.part = self.parts.pop(0); self.q = fetch(get_url(self.part)); self.hp = hashlib.sha256(); self.pn = 0; self.tries = 0
        return True

    def read(self, size=-1):
        want = size if size and size > 0 else 1 << 62
        while len(self.buf) < want and not self.done:
            if self.q is None and not self._next_part():
                tail = self.dec.flush(); self.buf += tail; self.done = True; break
            b = self.q.stdout.read(8 << 20)
            if not b:
                if not self._next_part():
                    tail = self.dec.flush(); self.buf += tail; self.done = True
                continue
            self.hp.update(b); self.hg.update(b); self.pn += len(b)
            self.buf += self.dec.decompress(b)
        out, self.buf = self.buf[:want], self.buf[want:]
        self.ht.update(out); self.n += len(out)
        return out

    def finish(self, d):
        try:
            while not self.done:  # read to the end so the last part is checked; any byte here is too many
                if self.read(1 << 20):
                    return f"layer {d} is longer than its recorded size"
        except OSError:
            pass
        if self.err:
            return self.err
        if self.buf:
            return f"layer {d} is longer than its recorded size"
        if self.hg.hexdigest() != self.L["gz_sha256"]:
            return f"layer {d} gzip sha256 mismatch"
        if "sha256:" + self.ht.hexdigest() != d or self.n != self.L["tar_bytes"]:
            return f"layer {d} content does not match its diff_id"
        return None


def main():
    global URL_DIR
    plan, work = json.load(open(sys.argv[1])), sys.argv[2]
    URL_DIR = sys.argv[3] if len(sys.argv) > 3 else None
    t0 = time.time()
    shutil.rmtree(work, ignore_errors=True)  # older loader versions staged layers here
    p = fetch(plan["record_url"])
    raw = p.stdout.read()
    if p.wait() != 0 or hashlib.sha256(raw).hexdigest() != plan["record_sha256"]:
        fail("image record sha256 mismatch or download failed")
    rec = json.loads(raw)
    cfg = rec["config"].encode()
    if "sha256:" + hashlib.sha256(cfg).hexdigest() != rec["image_id"]:
        fail("config does not hash to the image id")
    if json.loads(cfg)["rootfs"]["diff_ids"] != rec["layers"]:
        fail("record layers differ from the config's diff_ids")
    # Layers the daemon already holds (same diff_id chain as a local image, e.g. the template's base) are skipped:
    # docker load does not open the file of a layer whose chain it already has. The rest stream straight into
    # `docker load` (no copy on disk here), and each is checked against its diff_id as it streams; docker also
    # checks every loaded layer's diff_id against the config itself.
    have = local_chains()
    gz_total = [0]
    ih = rec["image_id"][7:]
    names = [f"{d[7:]}/layer.tar" for d in rec["layers"]]
    manifest = json.dumps([{"Config": f"{ih}.json", "RepoTags": [plan["tag"] + ":latest"], "Layers": names}]).encode()
    ld = subprocess.Popen([DOCKER, "load"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    skipped, sent, errs = 0, set(), []
    try:
        with tarfile.open(fileobj=ld.stdin, mode="w|", format=tarfile.GNU_FORMAT) as tf:  # GNU: base-256 sizes, so a layer over 8 GiB fits (f02654)
            for name, data in (("manifest.json", manifest), (f"{ih}.json", cfg)):
                ti = tarfile.TarInfo(name); ti.size = len(data); tf.addfile(ti, io.BytesIO(data))
            for k, d in enumerate(rec["layers"]):
                if tuple(rec["layers"][:k + 1]) in have:
                    skipped += 1; continue
                if d in sent:
                    continue
                L = plan["layers"].get(d)
                if not L:
                    errs.append(f"no plan for layer {d}"); break
                ti = tarfile.TarInfo(f"{d[7:]}"); ti.type = tarfile.DIRTYPE; ti.mode = 0o755; tf.addfile(ti)
                r = LayerReader(L, gz_total)
                ti = tarfile.TarInfo(f"{d[7:]}/layer.tar"); ti.size = L["tar_bytes"]
                tf.addfile(ti, r)
                err = r.finish(d)
                if err:
                    errs.append(err); break
                sent.add(d)
    except (BrokenPipeError, OSError, tarfile.TarError) as e:
        errs.append(f"stream to docker load broke: {e}")
    try:
        ld.stdin.close()
    except OSError:
        pass
    ld.stdin = None  # closed above; communicate() must not flush it again
    out, err = ld.communicate()
    if errs:
        subprocess.run([DOCKER, "rmi", "-f", plan["tag"]], capture_output=True)
        fail("; ".join(errs) + (" | docker: " + err.decode(errors="replace")[-200:] if err else ""))
    if ld.returncode != 0:
        fail("docker load failed: " + err.decode(errors="replace")[-300:])
    got = subprocess.run([DOCKER, "image", "inspect", plan["tag"], "--format", "{{.Id}}"], capture_output=True, text=True).stdout.strip()
    if got != rec["image_id"]:
        subprocess.run([DOCKER, "rmi", "-f", plan["tag"]], capture_output=True)
        fail(f"loaded image id {got[:19]} differs from the record")
    print("LOAD " + json.dumps({"image_id": got, "layers": len(rec["layers"]), "layers_skipped_present": skipped, "gz_bytes": gz_total[0],
                                "secs": round(time.time() - t0)}), flush=True)


if __name__ == "__main__":
    main()
