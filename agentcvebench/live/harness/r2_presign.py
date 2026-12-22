#!/usr/bin/env python3
"""Presigned R2 URLs (S3 SigV4, query-string auth) for the direct sandbox -> R2 route. Stdlib only.

Run as:  python3 harness/r2_presign.py <bucket> <method:PUT|GET|DELETE> <expires_s> <key> [<key> ...]
The key values come from the environment  (AGENTCVEBENCH_R2_ACCESS_KEY_ID,
AGENTCVEBENCH_R2_SECRET_ACCESS_KEY, AGENTCVEBENCH_R2_ENDPOINT). They are never printed, logged or written anywhere;
only the presigned URLs are printed (one JSON line: {"urls": {key: url}}). A URL is valid for <expires_s> seconds
(at most 900) and for one object and one method; that is all an E2B sandbox ever receives.
"""
import datetime as dt, hashlib, hmac, json, os, sys, urllib.parse

NAMES = ("AGENTCVEBENCH_R2_ACCESS_KEY_ID", "AGENTCVEBENCH_R2_SECRET_ACCESS_KEY", "AGENTCVEBENCH_R2_ENDPOINT")


def presign(ak, sk, endpoint, bucket, key, method, expires):
    u = urllib.parse.urlparse(endpoint if "://" in endpoint else "https://" + endpoint)
    host = u.netloc
    now = dt.datetime.now(dt.timezone.utc)
    amz, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    region, service = "auto", "s3"
    scope = f"{day}/{region}/{service}/aws4_request"
    path = "/" + urllib.parse.quote(bucket, safe="") + "/" + urllib.parse.quote(key, safe="/-_.~")
    q = {"X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Credential": f"{ak}/{scope}", "X-Amz-Date": amz,
         "X-Amz-Expires": str(expires), "X-Amz-SignedHeaders": "host"}
    cq = "&".join(f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}" for k, v in sorted(q.items()))
    creq = "\n".join([method, path, cq, f"host:{host}\n", "host", "UNSIGNED-PAYLOAD"])
    sts = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(creq.encode()).hexdigest()])
    k = ("AWS4" + sk).encode()
    for part in (day, region, service, "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    return f"https://{host}{path}?{cq}&X-Amz-Signature={sig}"


def main():
    if len(sys.argv) < 5:
        sys.exit(__doc__)
    bucket, method, expires, keys = sys.argv[1], sys.argv[2].upper(), min(int(sys.argv[3]), 900), sys.argv[4:]
    if method not in ("PUT", "GET", "DELETE"):
        sys.exit("method must be PUT, GET or DELETE")
    missing = [n for n in NAMES if not os.environ.get(n)]
    if missing:
        sys.exit("missing in the environment : " + ", ".join(missing))
    ak, sk, ep = (os.environ[n] for n in NAMES)
    print(json.dumps({"urls": {k: presign(ak, sk, ep, bucket, k, method, expires) for k in keys}}))


if __name__ == "__main__":
    main()
