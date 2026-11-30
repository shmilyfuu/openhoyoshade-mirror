import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import requests

OWNER = "shmilyfuu"
REPO = "openhoyoshade-mirror"
API = f"https://gitee.com/api/v5/repos/{OWNER}/{REPO}"
UPSTREAM = "https://api.github.com/repos/DuolaD/HoYoShade/releases?per_page=100"
TOKEN = os.environ["GITEE_TOKEN"]
TIMEOUT = (15, 120)

def request(method, url, *, auth=False, allowed=(200,), **kwargs):
    if auth:
        if "json" in kwargs:
            kwargs["json"]["access_token"] = TOKEN
        elif "files" in kwargs:
            kwargs["data"] = {"access_token": TOKEN}
        else:
            kwargs["params"] = {**kwargs.get("params", {}), "access_token": TOKEN}
    response = requests.request(method, url, timeout=TIMEOUT, **kwargs)
    if response.status_code not in allowed:
        raise RuntimeError(f"{method} {url.split('?')[0]}: HTTP {response.status_code}")
    return response

def version(tag):
    m = re.fullmatch(r"[Vv](\d+)\.(\d+)\.(\d+)(?:-(?:Beta|beta)\.(\d+))?", tag)
    if not m:
        return None
    a,b,c,d = m.groups()
    return int(a),int(b),int(c), d is None, int(d or 0)

def download(url, dest):
    with request("GET", url, stream=True) as r, dest.open("wb") as f:
        for chunk in r.iter_content(1024 * 1024):
            f.write(chunk)

def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

class SecurityReviewRequired(RuntimeError):
    pass

def asset_url(asset):
    url = asset.get("browser_download_url") or asset.get("browserDownloadUrl")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise RuntimeError("Missing public asset URL")
    return url

def gh_release(tag):
    response = request("GET", f"https://api.github.com/repos/{OWNER}/{REPO}/releases/tags/{tag}",
                       allowed=(200,404), headers={"Authorization":f"Bearer {os.environ['GH_TOKEN']}",
                                                   "Accept":"application/vnd.github+json"})
    return response.json() if response.status_code == 200 else None

def publish_github(root, tag, name, expected, prerelease):
    repo = f"{OWNER}/{REPO}"
    release = gh_release(tag)
    if release is None:
        args = ["gh","release","create",tag,str(root/name),str(root/(name+".sha256")),
                "--repo",repo,"--target",os.environ["GITHUB_SHA"],"--title",f"OpenHoYoShade {tag}",
                "--notes",f"非官方镜像。上游：https://github.com/DuolaD/HoYoShade/releases/tag/{tag}\n原始发行包及 SHA-256 校验文件。"]
        if prerelease:
            args.extend(["--prerelease","--latest=false"])
        else:
            args.append("--latest")
        subprocess.run(args,check=True)
    else:
        existing = {a["name"]:a for a in release.get("assets",[])}
        for n in (name,name+".sha256"):
            if n in existing:
                download(asset_url(existing[n]),root/("github-existing-"+n))
                if digest(root/("github-existing-"+n))!=digest(root/n):
                    raise RuntimeError("Existing GitHub attachment differs from upstream")
            else:
                subprocess.run(["gh","release","upload",tag,str(root/n),"--repo",repo],check=True)
    release=gh_release(tag)
    if release and bool(release.get("prerelease")) != prerelease:
        subprocess.run(["gh","release","edit",tag,"--repo",repo,
                        "--prerelease="+str(prerelease).lower(),
                        "--latest="+str(not prerelease).lower()],check=True)
        release=gh_release(tag)
    if not release or release.get("draft") or bool(release.get("prerelease"))!=prerelease:
        raise RuntimeError("GitHub release is unavailable")
    files={a["name"]:a for a in release["assets"]}
    for n in (name,name+".sha256"):
        download(asset_url(files[n]),root/("github-public-"+n))
        if digest(root/("github-public-"+n))!=digest(root/n):
            raise RuntimeError("GitHub public attachment verification failed")
    return {"tag":tag,"name":name,"sha256":expected,"size":(root/name).stat().st_size,
            "url":asset_url(files[name]),"checksum_url":asset_url(files[name+".sha256"])}

def sync_gitee_refs(tag):
    request("GET","https://gitee.com/api/v5/user",auth=True)
    remote=f"https://gitee.com/{OWNER}/{REPO}.git"
    with tempfile.TemporaryDirectory() as d:
        helper=Path(d)/"askpass"
        helper.write_text('#!/bin/sh\ncase "$1" in *Username*) echo oauth2;; *) printf "%s\\n" "$GITEE_TOKEN";; esac\n')
        helper.chmod(0o700)
        env={**os.environ,"GIT_ASKPASS":str(helper),"GIT_TERMINAL_PROMPT":"0"}
        # A separately imported repository can have different history. Preserve it.
        subprocess.run(["git","fetch",remote,"refs/heads/main:refs/remotes/gitee/main"],env=env,check=True)
        result=subprocess.run(["git","merge-base","--is-ancestor","refs/remotes/gitee/main","HEAD"])
        if result.returncode==0:
            subprocess.run(["git","push",remote,"HEAD:refs/heads/main"],env=env,check=True)
        elif result.returncode==1:
            print("Gitee main differs from GitHub history; main unchanged (no force push)",flush=True)
        else:
            raise RuntimeError("Unable to compare Gitee branch history")
        # Existing tags remain immutable.
        tags=subprocess.run(["git","ls-remote","--tags",remote,f"refs/tags/{tag}"],env=env,check=True,capture_output=True,text=True)
        local=subprocess.run(["git","rev-parse",f"refs/tags/{tag}"],check=True,capture_output=True,text=True).stdout.strip()
        if tags.stdout.strip():
            existing=tags.stdout.split()[0]
            if existing!=local:
                print("Gitee existing tag differs; retained existing release tag",flush=True)
        else:
            subprocess.run(["git","push",remote,f"refs/tags/{tag}:refs/tags/{tag}"],env=env,check=True)

def publish_gitee(root,tag,name,expected,prerelease):
    r = request("GET", f"{API}/releases/tags/{tag}", auth=True, allowed=(200,404))
    if r.status_code==404 or not isinstance(r.json(),dict) or not r.json().get("id"):
        release = request("POST", f"{API}/releases", auth=True, allowed=(200,201), json={
            "tag_name":tag,"target_commitish":"main","name":f"OpenHoYoShade {tag}",
            "body":f"非官方镜像。上游：https://github.com/DuolaD/HoYoShade/releases/tag/{tag}\n原始发行包及校验文件。","prerelease":prerelease
        }).json()
    else:
        release = r.json()
        if bool(release.get("prerelease"))!=prerelease:
            release=request("PATCH",f"{API}/releases/{release['id']}",auth=True,json={"prerelease":prerelease}).json()
    endpoint = f"{API}/releases/{release['id']}/attach_files"
    existing = {a["name"]:a for a in request("GET", endpoint, auth=True).json()}
    for n in (name, name+".sha256"):
        if n in existing:
            test = root/("verify-"+n)
            download(asset_url(existing[n]), test)
            if digest(test) != digest(root/n):
                raise RuntimeError("Existing immutable attachment differs; inspect manually")
        else:
            # curl permits a longer upload deadline across the GitHub/Gitee link.
            p=subprocess.run(["curl","--silent","--show-error","--fail-with-body","--write-out","%{http_code}",
                "--connect-timeout","30","--max-time","7200","--speed-limit","1024","--speed-time","180","--request","POST",endpoint,
                "--form-string",f"access_token={TOKEN}","--form",f"file=@{root/n}",
                "--output",str(root/"upload-response.json")],capture_output=True)
            if p.returncode:
                code=p.stdout.decode("ascii",errors="replace").strip()
                response=root/"upload-response.json"
                detail=""
                if response.is_file():
                    try:
                        payload=json.loads(response.read_text(encoding="utf-8"))
                        if isinstance(payload,dict):
                            detail=str(payload.get("message") or payload.get("error") or "")[:300]
                    except (ValueError,OSError):
                        pass
                if TOKEN:
                    detail=detail.replace(TOKEN,"[redacted]")
                if code == "403" and "malicious file detected" in detail.lower():
                    raise SecurityReviewRequired(f"HTTP {code}: {detail}")
                raise RuntimeError(f"Attachment upload failed for {n}: HTTP {code}, curl exit {p.returncode}; {detail}")
            print(f"Uploaded {n}",flush=True)
    files = {a["name"]:a for a in request("GET",endpoint,auth=True).json()}
    for n in (name, name+".sha256"):
        download(asset_url(files[n]),root/("public-"+n))
        if digest(root/("public-"+n))!=digest(root/n):
            raise RuntimeError("Public mirror verification failed")
    return {"tag":tag,"name":name,"sha256":expected,"size":(root/name).stat().st_size,
            "url":asset_url(files[name]),"checksum_url":asset_url(files[name+".sha256"])}

def read_previous():
    path=Path("latest.json")
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))

def save_status(manifest,tag):
    Path("latest.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    subprocess.run(["git","add","latest.json"],check=True)
    if subprocess.run(["git","diff","--cached","--quiet"]).returncode:
        subprocess.run(["git","commit","-m",f"Record mirror status for {tag}"],check=True)
        subprocess.run(["git","push","origin","HEAD:main"],check=True)

def main():
    releases = request("GET", UPSTREAM, headers={"Authorization":f"Bearer {os.environ['GH_TOKEN']}","Accept":"application/vnd.github+json"}).json()
    candidates = []
    for release in releases:
        tag = release["tag_name"]
        v = version(tag)
        if release.get("draft") or v is None:
            continue
        name = f"OpenHoYoShade-{tag}.zip"
        assets = {a["name"]: a for a in release["assets"]}
        if name in assets and name+".sha256" in assets:
            candidates.append((v, tag, name, assets, bool(release.get("prerelease"))))
    if not candidates:
        raise RuntimeError("No supported upstream OpenHoYoShade release")
    _, tag, name, assets, prerelease = max(candidates, key=lambda a:a[0])
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        for n in (name, name+".sha256"):
            download(assets[n]["browser_download_url"], root/n)
        expected = (root/(name+".sha256")).read_text(encoding="utf-8-sig").split()[0].lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected) or digest(root/name)!=expected:
            raise RuntimeError("Upstream checksum mismatch")
        # Each destination is verified and recorded independently.
        previous=read_previous()
        manifest={"upstream":{"tag":tag,"name":name,"sha256":expected,"size":(root/name).stat().st_size,
                              "url":assets[name]["browser_download_url"],"prerelease":prerelease}}
        failures=[]
        for platform,publish in (("github",publish_github),("gitee",publish_gitee)):
            prior=previous.get(platform,{})
            state={"status":"pending","available":prior.get("available")}
            manifest[platform]=state
            # Beta.9 was explicitly rejected by the Gitee attachment scanner.
            known_rejection=expected=="ca982d326145b9b5e2f2c864fd484fa4ea098d731de6535c023678d5c8f99d77"
            blocked=known_rejection or (prior.get("status")=="review_required" and prior.get("blocked_sha256")==expected)
            if platform=="gitee":
                try:
                    subprocess.run(["git","fetch","origin",f"refs/tags/{tag}:refs/tags/{tag}"],check=True)
                    sync_gitee_refs(tag)
                    state["refs"]="checked"
                except Exception as e:
                    state["refs"]="failed"
                    print("Gitee source/tag sync failed:",str(e).replace(TOKEN,"[redacted]")[:300],flush=True)
            if platform=="gitee" and blocked and os.environ.get("GITEE_REVIEW_APPROVED")!="true":
                state.update(status="review_required",blocked_sha256=expected,error=prior.get("error","HTTP 403: malicious file detected and rejected"))
                print("Gitee: awaiting platform security review; no repeat upload",flush=True)
                save_status(manifest,tag)
                continue
            try:
                state.update(status="available",available=publish(root,tag,name,expected,prerelease))
                print(f"Verified {platform} release {tag}",flush=True)
            except SecurityReviewRequired as e:
                state.update(status="review_required",blocked_sha256=expected,error=str(e))
                failures.append(platform)
                print(f"{platform}: {e}",flush=True)
            except Exception as e:
                detail=str(e).replace(TOKEN,"[redacted]") if TOKEN else str(e)
                state.update(status="failed",error=detail[:500])
                failures.append(platform)
                print(f"{platform}: {detail[:500]}",flush=True)
            save_status(manifest,tag)
        save_status(manifest,tag)
        # A rejected Gitee attachment must be reviewed by the platform before retry.
        if failures:
            raise RuntimeError("Mirror destinations requiring attention: "+", ".join(failures))

if __name__=="__main__":
    main()
