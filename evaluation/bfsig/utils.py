"""Shared paths, archive collection, and native Truck-Factor utilities."""

import argparse
import collections
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import urllib.parse
import urllib.request

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = Path(os.environ.get("REPOATLAS_ROOT", SCRIPT_DIR.parents[1])).expanduser().resolve()
REFERENCE = SCRIPT_DIR / "reference"
WORK = Path(os.environ.get("BFSIG_DATA_DIR", REPO_ROOT / "dataset/evaluation/bfsig")).expanduser().resolve()
OUTPUT = Path(os.environ.get("BFSIG_OUTPUT_DIR", REPO_ROOT / "results/evaluation/bfsig")).expanduser().resolve()


ARCHIVE_REPOS = {'quarkus':'quarkusio/quarkus','flink':'apache/flink','compose-jb':'JetBrains/compose-multiplatform','compose-old':'JetBrains/compose-jb','mybatis-3':'mybatis/mybatis-3','elasticsearch':'elastic/elasticsearch'}
EXPECTED_EXTRACTS = json.loads((REFERENCE / 'archive-events.sha256.json').read_text())


def verify_extract(path, data):
    """Fingerprint event records independently of the service's row order."""
    expected = EXPECTED_EXTRACTS[path.name]
    lines = data.splitlines()
    digest = hashlib.sha256()
    for line in sorted(lines):
        digest.update(line + b'\n')
    if len(lines) != expected['rows'] or digest.hexdigest() != expected['sorted_lines_sha256']:
        raise ValueError(
            f'{path.name} differs from the frozen BFSig extract. '
            'Use the frozen event bundle with a fresh --data-dir. See evaluation/bfsig/README.md.'
        )
    return len(lines)


def fetch_extract(data_dir, key, kind):
    repo=ARCHIVE_REPOS[key]
    dest=data_dir / f'{key}-{kind}-six.jsonl'
    base=f"repo_name='{repo}' AND created_at<'2023-05-14'"
    if kind=='issue-index':
        query=f"SELECT DISTINCT number FROM github_events WHERE event_type='IssuesEvent' AND {base} AND number>0 FORMAT JSONEachRow"
    elif kind=='prs':
        query=f"""SELECT actor_login AS actor, creator_user_login AS creator, number,
              toString(created_at) AS time,toString(action) AS action,merge_commit_sha AS merge_sha,
              merged,toString(merged_at) AS merged_at,title,head_sha,
              extractAll(body,'(?i)(?:closes?|fix(?:es)?|resolves?) +#([0-9]+)') AS closes
          FROM github_events WHERE event_type='PullRequestEvent' AND {base} AND action IN ('opened','closed') FORMAT JSONEachRow"""
    elif kind=='comments':
        query=f"""SELECT actor_login AS login, number,toString(created_at) AS time,comment_id,
            extractAll(body,'(?i)https://github[.]com/{repo}/pull/([0-9]+)') AS pull_links
          FROM github_events WHERE event_type='IssueCommentEvent' AND {base} AND action='created' FORMAT JSONEachRow"""
    else:
        query=f"""SELECT toString(event_type) AS kind,actor_login AS login,number AS pr,
           toString(created_at) AS event_time,comment_id,path,original_commit_id,
           notEmpty(diff_hunk) AS has_hunk,toString(review_state) AS review_state
         FROM github_events WHERE event_type IN ('PullRequestReviewEvent','PullRequestReviewCommentEvent')
         AND {base} AND action='created' FORMAT JSONEachRow"""
        dest=data_dir / f'{key}-archive-events.jsonl'
    if dest.is_file():
        verify_extract(dest, dest.read_bytes())
        return
    req=urllib.request.Request('https://play.clickhouse.com/?'+urllib.parse.urlencode({'user':'play','query':query}))
    with urllib.request.urlopen(req,timeout=90) as response:data=response.read()
    row_count = verify_extract(dest, data)
    temp = dest.with_suffix(dest.suffix + '.part')
    temp.write_bytes(data)
    temp.replace(dest)
    print(key,kind,row_count,flush=True)

KINDS = ('prs', 'comments', 'reviews', 'issue-index')

def fetch_github_events(data_dir, *, offline=False):
    """Download or verify the frozen GitHub Archive extracts."""
    data_dir.mkdir(parents=True, exist_ok=True)
    if offline:
        files = [data_dir / f'{repo}-{kind}-six.jsonl' for repo in ARCHIVE_REPOS for kind in KINDS if kind != 'reviews']
        files += [data_dir / f'{repo}-archive-events.jsonl' for repo in ARCHIVE_REPOS]
        missing = [str(path) for path in files if not path.is_file()]
        if missing:
            raise FileNotFoundError('Missing cached archive extracts: ' + ', '.join(missing))
        for path in files:
            verify_extract(path, path.read_bytes())
        return
    errors = []
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        tasks = {pool.submit(fetch_extract, data_dir, repo, kind): (repo, kind)
                 for repo in ARCHIVE_REPOS for kind in KINDS}
        for task in concurrent.futures.as_completed(tasks):
            try:
                task.result()
            except Exception as error:
                repo, kind = tasks[task]
                errors.append(f'{repo} {kind}: {error}')
    if errors:
        raise RuntimeError('GitHub archive collection failed:\n' + '\n'.join(errors))


def inspect_alias(entry):
    (project,repo,_), candidates=entry
    for c in candidates[:3]:
        url=f"https://github.com/{repo}/commit/{c['sha']}"
        try:
            with urllib.request.urlopen(url,timeout=8) as f:html=f.read().decode()
        except (OSError,TimeoutError):
            continue
        for tag in re.findall(r'<script type="application/json"[^>]*>(.*?)</script>',html,re.S):
            authors=json.loads(tag).get('payload',{}).get('commitRoute',{}).get('commit',{}).get('authors',[])
            if not authors:continue
            a=authors[0]
            ident=re.search(r'/u/(\d+)',a.get('avatarUrl') or '')
            if ident and a.get('login'):
                values=tuple((a.get(k) or '').strip().casefold() for k in ['login','displayName','profileName'])
                if c['name'].strip().casefold() not in values:continue
                return dict(project=project,sha=c['sha'],name=c['name'],login=a['login'],id=int(ident[1]),source=url)
    return None


def resolve_truckfactor_aliases(data_dir):
    """Look up unresolved developer identities from the public commit pages."""
    data=json.loads((data_dir/'bfsig-truck-factor-unresolved.json').read_text())
    jobs={}
    for r in data:
        for group in r['unresolved_groups']:
            jobs.setdefault((r['project'],r['repository'],group[0]['sha']),group)

    with concurrent.futures.ThreadPoolExecutor(6) as p:
        results=[r for r in p.map(inspect_alias,jobs.items()) if r]
    print('Commit aliases verified:',len(results),'of',len(jobs))
    for r in results:print(r['project'],r['name'],r['login'])
    (data_dir/'bfsig-truck-factor-alias-proofs.json').write_text(json.dumps(results,indent=2))


def run_direct_truckfactor(data_dir, java, study):
    """Run native Truck-Factor on the target scopes, reusing verified tool checkpoints."""
    TOOL=REPO_ROOT / "Truck-Factor/gittruckfactor"
    JAVA_FLAGS = ('-Xmx512m', '-Dfile.encoding=UTF-8', '-Duser.language=en', '-Duser.country=US')
    fingerprint = hashlib.sha256(' '.join(JAVA_FLAGS).encode())
    for path in ('target/gittruckfactor-1.0.jar', 'config.properties',
                 'repo_info/alias.txt', 'repo_info/filtered-files.txt', 'repo_info/modules.txt'):
        with (TOOL / path).open('rb') as stream:
            fingerprint.update(hashlib.file_digest(stream, 'sha256').digest())
    TOOL_FINGERPRINT = fingerprint.hexdigest()
    scopes=collections.defaultdict(set)
    for r in study['rows']:
        scopes[r['project'],r['repository']].add(r['target'] or '.')
    jobs=[]
    for (p,repo),targets in sorted(scopes.items()):
        for i,t in enumerate(sorted(targets)):
            jobs.append((p,repo,i,t))
    assert len(jobs)==81

    def run_target(job):
        p,repo,index,target=job
        archive=data_dir/'native'/p
        logs=archive/'native-target-cli'
        logs.mkdir(exist_ok=True)
        output=logs/f'{index:03}.log'
        result=logs/f'{index:03}.json'
        if result.exists():
            data=json.loads(result.read_text())
            if data.get('target') == target and data.get('tool_fingerprint') == TOOL_FINGERPRINT:
                return data
        with tempfile.TemporaryDirectory(dir=archive) as directory:
            stage=Path(directory)
            for file in ['commitinfo.log','commitfileinfo.log']:
                (stage/file).symlink_to(archive/file)
            with (stage/'filelist.log').open('w') as f:
                for path in (archive/'filelist.log').open():
                    if target=='.' or path.startswith(target+'/'):f.write(path)
            with output.open('w') as f:
                subprocess.run([java,*JAVA_FLAGS,'-jar','target/gittruckfactor-1.0.jar',
                                str(stage),repo],cwd=TOOL,stdout=f,stderr=subprocess.STDOUT,check=True)
        text=output.read_text()
        match=re.search(r'^TF = (\d+) \(coverage = ',text,re.M)
        if not match:raise RuntimeError(f'{p}/{target}: native CLI returned no score in {output}')
        names=[line.rsplit(';',2)[0] for line in text[match.end():].splitlines() if re.fullmatch(r'.+;\d+;\d+\.\d+',line)]
        bf=int(match[1])
        assert bf==len(names),(p,target,bf,names)
        data=dict(project=p,target=target,bf=bf,developer_names=names,log=str(output.relative_to(data_dir)),
                  tool_fingerprint=TOOL_FINGERPRINT)
        temporary = result.with_suffix('.json.part')
        temporary.write_text(json.dumps(data))
        temporary.replace(result)
        return data

    with concurrent.futures.ThreadPoolExecutor(5) as pool:
        futures=[pool.submit(run_target,j) for j in jobs]
        results=[]
        for j in concurrent.futures.as_completed(futures):
            results.append(j.result())
            if len(results)%10==0:print(len(results),'of',len(jobs),'CLI runs finished',flush=True)
    assert len(results)==81
    (data_dir/'bfsig-truck-factor-direct-results.json').write_text(json.dumps(results,indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["resolve-truckfactor-aliases"])
    parser.add_argument("--data-dir", type=Path, default=WORK)
    args = parser.parse_args()
    resolve_truckfactor_aliases(args.data_dir.expanduser().resolve())
