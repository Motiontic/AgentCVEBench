#!/usr/bin/env python3
"""Save a built task image as content-addressed layers and upload them to R2 (agentcvebench-images) part by part.

    sudo python3 save_image.py <image> <outdir> <skipfile> [<url_dir>]      (DOCKER, DATA_ROOT in the environment)

No `docker save`: Docker 20.10 writes the whole image (base layer included, 6-11 GB on v4/v5) to its own temp
folder before streaming, and the v4/v5 disks cannot hold that. Instead each layer's exact tar is rebuilt from
Docker's own storage, the way `docker save` rebuilds it: the layer's tar-split record
(<data-root>/image/overlay2/layerdb/sha256/<chain id>/tar-split.json.gz: the raw tar headers and padding, in order,
plus the name and size of each file body) is replayed, taking file bodies from <data-root>/overlay2/<cache id>/diff.
The image config is read from <data-root>/image/overlay2/imagedb/content/sha256/<image id>, so its sha256 is the
image id by construction.

Only layers not in <skipfile> (i.e. not in R2 yet) are touched. For each:
  pass 1 rebuilds the tar and hashes it; it must equal the diff_id in the image config, else the script stops
         before anything is uploaded;
  pass 2 rebuilds it again, gzips it (level 1, zlib gzip wrapper, mtime 0) into 250 MB parts and, with <url_dir>,
         uploads each part as soon as it is made, reads it back, checks its sha256 and deletes it, so at most one
         part is ever on disk. The driver (cloud.mjs) answers each `NEED <n> <key>` line by writing short-lived
         presigned URLs to <url_dir>/req-<n>.put and .get. Keys: bench-v1/layers/<diff hex>/<diff hex>.tar.gz.NNN.
Writes <outdir>/image.json:
    {image_id, config, layers: [diff_id...], new_layers: {diff_id: {gz_sha256, gz_bytes, tar_bytes, parts}}, uploaded}
load_image.py rebuilds a docker-save archive from these and checks that `docker load` gives the same image id.
"""
import base64, gzip, hashlib, json, os, subprocess, sys, time, zlib

PART = 250_000_000
DOCKER = os.environ.get("DOCKER", "docker")
DATA_ROOT = os.environ["DATA_ROOT"]
PREFIX = os.environ.get("IMG_PREFIX", "bench-v1")
LAYERDB = os.path.join(DATA_ROOT, "image", "overlay2", "layerdb", "sha256")


def chain_ids(diffs):
    out = [diffs[0]]
    for d in diffs[1:]:
        out.append("sha256:" + hashlib.sha256(f"{out[-1]} {d}".encode()).hexdigest())
    return out


def layer_stream(chain):
    """Yield the exact bytes of one layer tar, replayed from its tar-split record (vbatts/tar-split asm)."""
    ldir = os.path.join(LAYERDB, chain[7:])
    diff = os.path.join(DATA_ROOT, "overlay2", open(os.path.join(ldir, "cache-id")).read().strip(), "diff")
    with gzip.open(os.path.join(ldir, "tar-split.json.gz"), "rt") as ts:
        for line in ts:
            e = json.loads(line)
            if e["type"] == 2:  # segment: raw header / padding bytes
                if e.get("payload"):
                    yield base64.b64decode(e["payload"])
            elif e["type"] == 1 and e.get("size"):  # file body, taken from the layer's diff folder
                name = base64.b64decode(e["name_raw"]).decode("utf-8", "surrogateescape") if e.get("name_raw") else e["name"]
                rel = name[2:] if name.startswith("./") else name.lstrip("/")
                left = e["size"]
                with open(os.path.join(diff, rel), "rb") as f:
                    while left:
                        b = f.read(min(8 << 20, left))
                        if not b:
                            raise SystemExit(f"layer {chain}: file {name} shorter than its tar-split size")
                        left -= len(b)
                        yield b


def upload(path, key, url_dir, req):
    """Ask the driver for URLs, PUT the part, read it back and compare. Exits if it never comes back clean."""
    want = hashlib.sha256(open(path, "rb").read()).hexdigest()
    for attempt in range(3):
        n = f"{req}-{attempt}"
        print(f"NEED {n} {key}", flush=True)
        put, get = os.path.join(url_dir, f"req-{n}.put"), os.path.join(url_dir, f"req-{n}.get")
        t0 = time.time()
        while not os.path.exists(get):
            if time.time() - t0 > 600:
                sys.exit(f"no URL for {key} after 600 s")
            time.sleep(0.5)
        time.sleep(0.2)
        h = subprocess.run(["sh", "-c", 'curl -sS --max-time 1800 -o /dev/null -w "%{http_code}" -X PUT -T "$0" "$(cat "$1")"',
                            path, put], capture_output=True, text=True).stdout.strip()
        back = subprocess.run(["sh", "-c", 'curl -sS --max-time 1800 "$(cat "$0")" | sha256sum | cut -c1-64', get],
                              capture_output=True, text=True).stdout.strip()
        for f in (put, get):
            try:
                os.remove(f)
            except OSError:
                pass
        if h == "200" and back == want:
            return
        print(f"RETRY {key} http={h} readback_ok={back == want}", flush=True)
        time.sleep(10 * (attempt + 1))
    sys.exit(f"part {key} did not upload cleanly")


def main():
    image, out, skipf = sys.argv[1:4]
    url_dir = sys.argv[4] if len(sys.argv) > 4 else None
    skip = set(open(skipf).read().split()) if os.path.exists(skipf) else set()
    os.makedirs(os.path.join(out, "layers"), exist_ok=True)
    iid = subprocess.run([DOCKER, "image", "inspect", "-f", "{{.Id}}", image], capture_output=True, text=True, check=True).stdout.strip()
    cfg = open(os.path.join(DATA_ROOT, "image", "overlay2", "imagedb", "content", "sha256", iid[7:]), "rb").read()
    assert "sha256:" + hashlib.sha256(cfg).hexdigest() == iid, "image config does not hash to the image id"
    layers = json.loads(cfg)["rootfs"]["diff_ids"]
    chains = chain_ids(layers)
    for c, d in zip(chains, layers):
        assert open(os.path.join(LAYERDB, c[7:], "diff")).read().strip() == d, f"layerdb {c} does not hold {d}"

    new, req = {}, [0]
    for c, d in zip(chains, layers):
        if d in skip or d in new:
            continue
        # pass 1: rebuild and hash only, nothing written
        h, n = hashlib.sha256(), 0
        for b in layer_stream(c):
            h.update(b); n += len(b)
        if "sha256:" + h.hexdigest() != d:
            sys.exit(f"rebuilt layer {d} hashes to sha256:{h.hexdigest()}: not uploaded")
        # pass 2: gzip into parts; with url_dir upload each part as soon as it exists, then delete it
        hg, h2, total, k, parts, buf = hashlib.sha256(), hashlib.sha256(), 0, 0, [], bytearray()
        z = zlib.compressobj(1, zlib.DEFLATED, 31)

        def flush(data, k, d=d):
            name = f"{d[7:]}.tar.gz.{k:03d}"
            path = os.path.join(out, "layers", name)
            with open(path, "wb") as f:
                f.write(data)
            rec = {"name": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
            if url_dir:
                req[0] += 1
                upload(path, f"{PREFIX}/layers/{d[7:]}/{name}", url_dir, req[0])
                os.remove(path)
            return rec
        for b in layer_stream(c):
            h2.update(b)
            cz = z.compress(b)
            if cz:
                hg.update(cz); total += len(cz); buf += cz
            while len(buf) >= PART:
                parts.append(flush(bytes(buf[:PART]), k)); del buf[:PART]; k += 1
        cz = z.flush()
        hg.update(cz); total += len(cz); buf += cz
        if buf or not parts:
            parts.append(flush(bytes(buf), k))
        if "sha256:" + h2.hexdigest() != d:
            sys.exit(f"layer {d} changed between the two passes")
        new[d] = {"gz_sha256": hg.hexdigest(), "gz_bytes": total, "tar_bytes": n, "parts": parts}
    rec = {"image_id": iid, "config": cfg.decode(), "layers": layers, "new_layers": new,
           "repo_tags": [image if ":" in image.split("/")[-1] else image + ":latest"], "uploaded": bool(url_dir),
           "method": "tar-split replay (no docker save)"}
    json.dump(rec, open(os.path.join(out, "image.json"), "w"), indent=1)
    print("SAVE " + json.dumps({"image_id": iid, "layers": len(layers), "new_layers": len(new),
                                "new_gz_bytes": sum(v["gz_bytes"] for v in new.values()), "uploaded": bool(url_dir)}), flush=True)


if __name__ == "__main__":
    main()
