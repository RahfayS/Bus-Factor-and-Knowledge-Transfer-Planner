"""Replay the RepoAtlas and Truck-Factor evaluation on the BFSig benchmark."""

import argparse
import base64
import bisect
import collections
import concurrent.futures
import csv
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from statistics import mean
from urllib.parse import unquote

from export import write_review_ablation, write_six_signal_results, write_truckfactor_comparison
from utils import OUTPUT, REFERENCE, REPO_ROOT, SCRIPT_DIR, WORK, fetch_github_events, run_direct_truckfactor

sys.path.insert(0, str(REPO_ROOT))
from data_preprocessing.project_evidence import IdentityRegistry
from evaluation.bus_factor.knowledge import qualify, remove
from evaluation.bus_factor.reference import selection_metrics
from evaluation.signal_abalation.signal import CHANNELS, combine, qualify_channels


def java_executable():
    """Find a Java runtime without mistaking a platform launcher for one."""
    configured = os.environ.get("GTF_JAVA")
    if configured:
        candidates = [str(Path(configured).expanduser())]
    else:
        home = os.environ.get("JAVA_HOME")
        candidates = [str(Path(home).expanduser() / "bin/java")] if home else []
        candidates.append("java")
        if sys.platform == "darwin":
            for prefix in (Path("/opt/homebrew"), Path("/usr/local")):
                opt = prefix / "opt"
                candidates.append(str(opt / "openjdk/bin/java"))
                candidates.extend(str(path / "bin/java") for path in sorted(opt.glob("openjdk@*"), reverse=True))

    for candidate in dict.fromkeys(candidates):
        executable = shutil.which(candidate)
        if not executable:
            continue
        try:
            probe = subprocess.run(
                [executable, "-version"], capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        version = re.search(r'\bversion "(?:1\.)?(\d+)', probe.stderr + probe.stdout)
        if probe.returncode == 0 and version and int(version.group(1)) >= 11:
            return executable

    if configured:
        raise ValueError(f"GTF_JAVA={configured!r} did not launch Java 11 or newer. Point it to a working Java executable.")
    raise ValueError("Java 11 or newer is required. Install a JDK or set GTF_JAVA to its bin/java executable.")


def verify_results(output):
    expected = json.loads((REFERENCE / "expected-results.sha256.json").read_text())
    mismatches = []
    for name, digest in expected.items():
        path = output / name
        if not path.is_file():
            mismatches.append(f"{name} (missing)")
            continue
        with path.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != digest:
            mismatches.append(f"{name} (contents differ)")
    if mismatches:
        raise SystemExit("BFSig result verification failed: " + ", ".join(mismatches))
    print(f"Verified {len(expected)} result CSVs against the reference run.")


# Shared snapshot and identity loading, then the review-only ablation.
REPOS = {
    'quarkus': 'quarkusio/quarkus',
    'flink': 'apache/flink',
    'compose-jb': 'JetBrains/compose-multiplatform',
    'mybatis-3': 'mybatis/mybatis-3',
    'elasticsearch': 'elastic/elasticsearch',
}
TARGETS = [
    (11, 'quarkus', 'test-framework', 'test-framework', 'stuartwdouglas'),
    (51, 'flink', 'flink-streaming-java/src', 'flink-streaming-java/src', 'zentol gaoyunhaii zhuzhurk 1996fanrui'),
    (59, 'compose-jb', 'web/core', 'html/core', 'eymar'),
    (61, 'compose-jb', 'web/compose-compiler-integration', 'html/compose-compiler-integration', 'eymar igordmn dima-avdeev-jb'),
    (62, 'compose-jb', 'examples/web-compose-bird', 'examples/html/compose-bird', 'eymar igordmn dima-avdeev-jb'),
    (63, 'compose-jb', 'examples/web-with-react', 'examples/html/with-react', 'eymar igordmn dima-avdeev-jb'),
    (67, 'compose-jb', 'gradle-plugins/compose', 'gradle-plugins/compose', 'eymar dima-avdeev-jb igordmn'),
    (73, 'compose-jb', 'Whole Project', '', 'igordmn AlexeyTsvetkov dima-avdeev-jb'),
]
with (REFERENCE / 'bfsig-github-identity-audit.csv').open(encoding='utf-8') as audit_file:
    AUDIT = list(csv.DictReader(audit_file))
ACCOUNT_IDS = {r['github_login'].casefold():int(r['github_account_id']) for r in AUDIT if r['status']=='verified'}
def nkey(s):
    return ''.join(c for c in unicodedata.normalize('NFKD',s).casefold() if c.isalnum())

def parse_commits(data, project):
    commits = {}
    for line in (data/'native'/project/'commitinfo.log').read_text().splitlines():
        m = re.fullmatch(r'([0-9a-f]{40})-;-(.*?)-;-(.*?);-(\d+)-;-(.*?)-;-(.*?);-(\d+)-;-(.*)',line)
        if m:
            sha,name,email,authored,cname,cemail,committed,_=m.groups()
            commits[sha]=(name,email.removesuffix('-'),int(authored),int(committed),cname,cemail.removesuffix('-'))
    return commits

def histories(data, project):
    tracked = set((data/'native'/project/'filelist.log').read_text().splitlines())
    files = {p if p in tracked else unquote(p) for p in (data/'native'/project/'manifest.txt').read_text().splitlines()}
    if not files or not files<=tracked:raise ValueError(f'Unreconciled native file universe for {project}')
    commits = parse_commits(data, project)
    head, first = next(iter(commits.items()))
    cutoff = first[3]
    # Historical implementations on known snapshot files, as in RepoAtlas Coverage.
    changes = collections.defaultdict(list)
    renames = collections.defaultdict(set)
    for line in (data/'native'/project/'commitfileinfo.log').read_text().splitlines():
        parts=line.split(';',3)
        if len(parts)!=4:continue
        sha,action,old,path=parts
        if path not in files or sha not in commits or commits[sha][3]>cutoff:continue
        if action not in ('DELETED','REMOVED'):changes[sha].append(path)
        if action=='RENAMED':renames[old].add(path)
    return files, commits, changes, renames, head, cutoff

def load_review_events(data, project, cutoff, max_delay):
    aliases = [project] + (['compose-old'] if project=='compose-jb' else [])
    events=[]
    for alias in aliases:
        with (data/f'{alias}-archive-events.jsonl').open() as f:
            for line in f:
                record=json.loads(line)
                record['time']=int(dt.datetime.fromisoformat(record['event_time']).replace(tzinfo=dt.timezone.utc).timestamp())
                if record['time']<=cutoff and record['login']:events.append(record)
    submissions=collections.defaultdict(set)
    for e in events:
        if e['kind']=='PullRequestReviewEvent' and e['review_state'] in ('approved','commented','changes_requested','dismissed'):
            submissions[e['pr'],e['login'].casefold()].add(e['time'])
    times={k:sorted(v) for k,v in submissions.items()}
    paired={}
    for e in events:
        if e['kind']!='PullRequestReviewCommentEvent' or not(e['path'] and e['has_hunk'] and e['original_commit_id'] and e['comment_id']):continue
        matched=times.get((e['pr'],e['login'].casefold()),[])
        i=bisect.bisect_left(matched,e['time'])
        j=bisect.bisect_right(matched,e['time']+max_delay)
        if j-i==1:paired[e['comment_id']]=e
    return events,paired

def profiles(project, commits, paired):
    # Only bridge a historical email to GitHub when an audited repository commit
    # supplies both its SHA and GitHub account or the address inherently encodes its public ID.
    profiles = []
    id_to_login={account:login for login,account in ACCOUNT_IDS.items()}
    login_to_id=dict(ACCOUNT_IDS)
    for rec in AUDIT:
        if rec['repository']!=REPOS[project] or rec['status']!='verified':continue
        sha=rec['evidence_url'].rsplit('/',1)[-1]
        user=int(rec['github_account_id'])
        login=rec['github_login']
        if sha in commits:
            name,email,_,_,cname,cemail=commits[sha]
            if nkey(name)==nkey(rec['matched_name']): profiles.append({'email':email,'id':user,'login':login})
            elif nkey(cname)==nkey(rec['matched_name']):profiles.append({'email':cemail,'id':user,'login':login})
    proof=REFERENCE/'bfsig-selected-verified.json'
    for record in json.loads(proof.read_text()) if proof.exists() else []:
        if record['project']!=project or 'id' not in record:continue
        name,email,*_=commits[record['sha']]
        if nkey(name)!=nkey(record['name']):raise ValueError('Commit identity proof mismatch')
        i=record['id'];login=record['login']
        profiles.append({'email':email,'id':i,'login':login})
        login_to_id[login.casefold()]=i
        id_to_login[i]=login
    for name,email,*_ in commits.values():
        m=re.fullmatch(r'(\d+)\+([^@]+)@users\.noreply\.github\.com',email,re.I)
        if m and m[2].casefold() not in login_to_id:
            login_to_id[m[2].casefold()]=int(m[1])
            id_to_login.setdefault(int(m[1]),m[2])
    profiles.extend({'id':i,'login':l} for l,i in login_to_id.items())
    profiles.extend({'name':name,'email':email} for name,email,*_ in commits.values())
    registry=IdentityRegistry(profiles)
    actors={k:dict(v) for k,v in registry.actors.items()}
    for e in paired.values():
        login=e['login'].casefold()
        key=f'github:{login_to_id[login]}' if login in login_to_id else f'login:{login}'
        if key not in actors:actors[key]={'is_bot':login.endswith('[bot]'),'username':e['login']}
    return registry,actors,id_to_login,login_to_id

def evaluate_review_ablation(data, *, max_delay=2, allow_renames=True):
    out=[]
    provenance={}
    for project in dict.fromkeys(target[1] for target in TARGETS):
        files,commits,changes,renames,head,cutoff=histories(data, project)
        events,paired=load_review_events(data, project, cutoff, max_delay)
        registry,actors,display,login_to_id=profiles(project,commits,paired)
        implementation=collections.defaultdict(lambda:collections.defaultdict(set))
        review_paths=collections.defaultdict(lambda:collections.defaultdict(set))
        for sha,paths in changes.items():
            name,email,*_=commits[sha]
            actor=registry.resolve({'name':name,'email':email})
            if not actor:continue
            for path in paths:implementation[path][actor].add(sha)
        for e in paired.values():
            login=e['login'].casefold()
            actor=f'github:{login_to_id[login]}' if login in login_to_id else f'login:{login}'
            if actors[actor].get('is_bot') is True:continue
            path=e['path']
            # The four survey folders moved. Translate only one-to-one renames
            # from the exported Git history for the four declared target pairs.
            if allow_renames and path not in files and len(renames.get(path,set()))==1:
                new=next(iter(renames[path]))
                if any(p==project and old!=target and path.startswith(old+'/') and new.startswith(target+'/')
                       for _,p,old,target,_ in TARGETS if target):
                    path=new
            if path in files:review_paths[path][actor].add(e['pr'])
        provenance[project]={'sha':head,'cutoff':dt.datetime.fromtimestamp(cutoff,dt.timezone.utc).isoformat(),
                             'native_files':len(files),'archive_events':len(events),'time_linked_inline_comments':len(paired)}
        for row,p,survey_target,target,values in TARGETS:
            if p!=project:continue
            expected=values.split()
            ref={'eligible':True,'people':[{'person_id':f'github:{ACCOUNT_IDS[v.casefold()]}'} for v in expected]}
            scope={f for f in files if not target or f.startswith(target+'/')}
            record={'survey_row':row,'repository':REPOS[p],'survey_target':survey_target,'snapshot_target':target or 'Whole Project',
                    'reference_bf':len(expected),'reference_logins':expected,'native_files':len(scope),
                    'files_with_joined_review_evidence':sum(bool(review_paths.get(path)) for path in scope),
                    'distinct_joined_review_prs':len({pr for path in scope for ids in review_paths.get(path,{}).values() for pr in ids})}
            for use,key in [(False,'commits_only'),(True,'commits_plus_archive_reviews')]:
                qualified=qualify(scope,implementation,review_paths,actors,use_reviews=use)
                selection=remove(qualified)
                metrics=selection_metrics(selection,ref,len(expected))
                selected=metrics['selected_actor_ids']
                def shown(a):
                    if a.startswith('github:'):return display.get(int(a.split(':')[1]),a)
                    if a.startswith('login:'):return a.removeprefix('login:')+' [archive login]'
                    return '[unresolved commit identity]'
                # Archive-only logins cannot support a point identity score unless linked to a GitHub ID.
                unresolved_logins=sum(a.startswith('login:') for a in selected)
                strict_f1=metrics.get('f1') if metrics['developer_eligible'] and not unresolved_logins else None
                observed_tp=len(set(selected)&{r['person_id'] for r in ref['people']})
                unresolved=unresolved_logins+len(metrics['unresolved_email_identities'])
                lower=2*observed_tp/(len(selected)+len(expected))
                upper=2*min(len(expected),observed_tp+unresolved)/(len(selected)+len(expected))
                record[key]={'predictions':[shown(a) for a in selected],'f1':strict_f1,
                             'f1_lower':lower,'f1_upper':upper,'unresolved_selected':unresolved,
                             'review_only_owner_pairs':selection['review_only_owner_pairs'],
                             'initial_covered_files':selection['initial_covered_files']}
                record[key]['selected_ids']=selected
            out.append(record)
    return sorted(out,key=lambda x:x['survey_row']),provenance

# Six-signal ablation and comparison with the archived BFSig predictions.
NAMES = {'full':list(CHANNELS), **{f'without_{c}':[d for d in CHANNELS if d!=c] for c in CHANNELS},
         **{f'only_{c}':[c] for c in CHANNELS}}
BFSIG = 'bfsig_jetbrains_betweenness'
CANONICAL = {old:new for _,_,old,new,_ in TARGETS if new and old!=new}
CANONICAL.update({'tutorials/Web':'tutorials/HTML','examples/web-landing':'examples/html/landing',
                  'web/core/src':'html/core/src','web':'html'})
VERIFIED_TRUTH = {i:set(s.split()) for i,_,_,_,s in TARGETS}

def tab(path):
    with zipfile.ZipFile(path) as z:
        strings=[''.join(t.text or '' for t in e.findall('.//{*}t')) for e in ET.fromstring(z.read('xl/sharedStrings.xml')).findall('{*}si')]
        for row in ET.fromstring(z.read('xl/worksheets/sheet1.xml')).findall('.//{*}row'):
            cells={}
            for cell in row.findall('{*}c'):
                v=cell.findtext('{*}v')
                if v is not None:
                    cells[re.match('[A-Z]+',cell.get('r'))[0]]=strings[int(v)] if cell.get('t')=='s' else v
            yield int(row.get('r')),cells

def survey(data):
    raw=[]
    for sheet_row,r in tab(data/'bfsig.xlsx'):
        if r.get('A') in REPOS and r.get('J','').replace('.','',1).isdigit():
            raw.append((sheet_row,r))
    published=collections.defaultdict(set)
    for _,r in tab(data/'bfsig-evaluation.xlsx'):
        if r.get('A') in REPOS and r.get('J','').replace('.','',1).isdigit() and r.get('W','').replace('.','',1).isdigit():
            published[r['A'],r['G'],int(float(r['J']))].add(int(float(r['W'])))
    seen=collections.defaultdict(set)
    out=[]
    for sheet_row,r in raw:
        p,t,bf=r['A'],r['G'],int(float(r['J']))
        vals=published[p,t,bf]
        if len(vals)>1:raise ValueError(f'Conflicting BFSig score for {p}/{t}/{bf}')
        if not vals:
            print('No published comparison score',sheet_row,p,t,bf,flush=True)
            continue
        target=CANONICAL.get(t,t.strip('/')) if t.casefold()!='whole project' else ''
        out.append({'row':sheet_row,'project':p,'label':bf,'survey_target':t,'target':target,
                    'workbook_bfsig':next(iter(vals))})
    return out

def load_signal_events(data, key, kind):
    aliases=[key]+(['compose-old'] if key=='compose-jb' else [])
    for alias in aliases:
        with (data/f'{alias}-{kind}-six.jsonl').open() as f:
            yield from map(json.loads,f)

def iso(epoch):
    return dt.datetime.fromtimestamp(epoch,dt.timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

def collect_signals(data, project):
    files,commits,changes,renames,head,cutoff=histories(data, project)
    archive,review_pairs=load_review_events(data, project, cutoff, 2)
    registry,actors,show,ids=profiles(project,commits,review_pairs)
    stop=iso(cutoff)
    implementation=collections.defaultdict(lambda:collections.defaultdict(set))
    for sha,paths in changes.items():
        name,email,*_=commits[sha]
        actor=registry.resolve({'name':name,'email':email})
        if actor and actors[actor].get('is_bot') is not True:
            for path in paths:implementation[path][actor].add(sha)
    counts={c:collections.defaultdict(lambda:collections.defaultdict(set)) for c in CHANNELS}
    counts['main_commits']=implementation
    stats={c:collections.Counter() for c in CHANNELS}

    def person(login):
        if not login or login.casefold().endswith('[bot]') or login.casefold() in {'flinkbot', 'github-actions', 'dependabot', 'renovate'}:return
        slug=login.casefold()
        actor=f'github:{ids[slug]}' if slug in ids else f'login:{slug}'
        if actor not in actors:actors[actor]={'username':login,'is_bot':False}
        return None if actors[actor].get('is_bot') is True else actor

    def event(channel,actor,i,paths,seen=True):
        if not actor:return
        if seen:stats[channel]['observed']+=1
        if not paths:return
        if seen:stats[channel]['scoped']+=1
        for path in paths:counts[channel][path][actor].add(i)

    seen_prs={e['pr'] for e in archive if e['pr']}
    observed={}
    merges=collections.defaultdict(set)
    scoped_merges=collections.Counter()
    closure_refs=collections.defaultdict(dict)
    for r in load_signal_events(data, project, 'prs'):
        pr=r['number']
        if not pr or r['time']>stop:continue
        seen_prs.add(pr)
        action=r['action']
        actor=r['actor'] if action=='closed' else r['creator'] or r['actor']
        key=(pr,action)
        if key not in observed or (action=='opened' and r['time']<observed[key][0]) or (action=='closed' and r['time']>observed[key][0]):
            observed[key]=(r['time'],actor)
        if action=='closed' and r['merged'] and '1970-01-01' < r['merged_at'] <=stop:
            if r['merge_sha'] in changes:
                merges[pr].update(changes[r['merge_sha']])
                scoped_merges['merge_sha']+=1
            elif r['head_sha'] in changes:
                merges[pr].update(changes[r['head_sha']])
                scoped_merges['head_sha_partial']+=1
        refs=set(map(int,r.get('closes',[])))
        refs.update(map(int,re.findall(r'(?i)(?:closes?|fix(?:es)?|resolves?)\s+#(\d+)',r.get('title',''))))
        for issue in refs:
            old=closure_refs[issue].get(pr,r['time'])
            closure_refs[issue][pr]=min(old,r['time'])

    for (pr,action),(_,actor) in observed.items():
        event('prs_opened' if action=='opened' else 'prs_closed',person(actor),pr,merges.get(pr,()))

    seen_reviews=set()
    for e in archive:
        if e['kind']=='PullRequestReviewEvent' and e['review_state']!='pending' and person(e['login']):
            seen_reviews.add((e['pr'],e['login'].casefold(),e['time']))
    stats['reviews']['observed']=len(seen_reviews)
    # Count archive-linked review comments by PR/reviewer/file, as RepoAtlas qualifies distinct PRs.
    for e in review_pairs.values():
        path=e['path']
        if path not in files and len(renames.get(path,set()))==1:
            new=next(iter(renames[path]))
            if any(path.startswith(a+'/') and new.startswith(b+'/') for a,b in CANONICAL.items()):path=new
        if path in files:
            stats['reviews']['scoped_inline_comments']+=1
            event('reviews',person(e['login']),e['pr'],[path],False)

    issue_numbers={r['number'] for r in load_signal_events(data, project, 'issue-index')}-seen_prs
    issue_messages=[]
    comment_ids=set()
    ignored=0
    for r in load_signal_events(data, project, 'comments'):
        number=r['number'];cid=r['comment_id']
        if not number or not cid or cid in comment_ids or r['time']>stop:continue
        comment_ids.add(cid)
        actor=person(r['login'])
        if not actor:continue
        if number in seen_prs:
            event('pr_comments',actor,number,merges.get(number,()))
        elif number in issue_numbers:
            for pr in map(int,r.get('pull_links',[])):
                old=closure_refs[number].get(pr,r['time'])
                closure_refs[number][pr]=min(old,r['time'])
            issue_messages.append((number,actor,r['time']))
        else:ignored+=1
    for number,actor,when in issue_messages:
        paths=set()
        for pr,linked in closure_refs.get(number,{}).items():
            if linked<=when:paths.update(merges.get(pr,()))
        event('issue_comments',actor,number,paths)

    stats['main_commits']['observed']=len(changes)
    stats['main_commits']['scoped']=len({i for p in implementation.values() for ids_here in p.values() for i in ids_here})
    for c in CHANNELS:
        stats[c]['scoped_files']=len(counts[c])
        stats[c]['scoped_actor_file_pairs']=sum(len(v) for v in counts[c].values())
    qualified=qualify_channels(files,counts,actors)[0]
    prof={'snapshot':head,'cutoff':stop+'Z','archive_pr_numbers':len(seen_prs),
          'merged_prs_with_snapshot_file_paths':len(merges),'pr_file_scope_sources':dict(scoped_merges),'issue_numbers':len(issue_numbers),
          'unclassified_conversation_comments':ignored,'signals':{c:dict(stats[c]) for c in CHANNELS}}
    for c in CHANNELS:prof['signals'][c]['qualified_actor_file_pairs']=sum(len(x) for x in qualified[c].values())
    return files,qualified,actors,show,ids,registry,prof

def bfsig_predictions(archive, project):
    path=next(n for n in archive.namelist() if f'/{project}-2023' in n and n.endswith('/jetbrainsBFResults.json'))
    rs=json.loads(archive.read(path))
    return {x['path'].strip('/'):next(i for i in x['info'] if i['significanceIndicator']=='betweennessCentrality') for x in rs}

def score_signal_cases(data, archive, rows, project):
    files,qualified,actors,show,ids,registry,profile=collect_signals(data, project)
    bpred=bfsig_predictions(archive, project)
    cache={}
    result=[]
    display_map={nkey(r['matched_name']):r['github_login'].casefold()
                 for r in AUDIT if r['status']=='verified' and r['repository']==REPOS[project]}
    name_index=collections.defaultdict(set)
    for name,email,*_ in parse_commits(data, project).values():
        name_index[email.casefold()].add(nkey(name))
    def as_identity(a):
        if a.startswith('github:'):return show.get(int(a[7:]),a).casefold()
        if a.startswith('login:'):return a[6:].casefold()
        return 'unverified'
    def developer_score(actual,truth):
        matches=len(set(actual)&truth)
        return 2*matches/(len(actual)+len(truth))
    for row in rows:
        survey_path,target=row['survey_target'],row['target']
        scope={f for f in files if not target or f.startswith(target+'/')}
        if not scope:
            print('No snapshot files',project,row['row'],survey_path,flush=True)
            result.append(dict(row,eligible=False,reason='no_snapshot_files'))
            continue
        if target not in cache:
            variants={}
            previous={}
            for name,channels in NAMES.items():
                subset={c:{p:val for p,val in qualified[c].items() if p in scope} for c in channels}
                owners=combine(scope,subset,channels)
                signature=tuple((p,tuple(owners[p]['owners'])) for p in sorted(owners))
                if signature in previous:
                    variants[name]=previous[signature]
                else:
                    s=remove(owners)
                    pred=[as_identity(u['unit_id']) for u in s['units']]
                    variants[name]={'count':s['native_bus_factor'],'prediction':pred,
                                    'covered_files':s['initial_covered_files']}
                    previous[signature]=variants[name]
            cache[target]=variants
        variants={k:dict(v) for k,v in cache[target].items()}
        entry=bpred.get(target)
        if entry is not None:
            pred=[]
            for dev in entry['developers']:
                mapped=registry.resolve({'email':dev['email']})
                a=as_identity(mapped) if mapped else 'unverified'
                if a=='unverified':
                    keys = name_index.get(dev['email'].casefold(), set())
                    candidates={display_map[n] for n in keys if n in display_map}
                    if len(keys)==1 and len(candidates)==1:a=next(iter(candidates))
                    else:a=display_map.get(nkey(dev.get('name') or ''),'unverified')
                pred.append(a)
            variants[BFSIG]={'count':entry['busFactor'],'prediction':pred}
        truth={v.casefold() for v in VERIFIED_TRUTH.get(row['row'],set())}
        for k,v in variants.items():
            v['error']=abs(v['count']-row['label'])
            v['nae']=v['error']/max(1,row['label'])
            if truth:
                v['f1']=developer_score(v['prediction'],truth)
                # Count unverified selected identities transparently. Point values are observed matches.
                v['f1_upper']=min(1,v['f1']+2*min(len(truth)-len(set(v['prediction'])&truth),v['prediction'].count('unverified'))/(len(truth)+len(v['prediction'])))
                v['unverified_selected']=v['prediction'].count('unverified')
        result.append(dict(row,eligible=True,files=len(scope),variants=variants,repository=REPOS[project]))
    return result,profile

def run_six_signal_ablation(data):
    inputs = survey(data)
    print('Published survey rows', len(inputs), flush=True)
    study = {'rows': [], 'provenance': {}}
    with zipfile.ZipFile(data / 'bfsig-replication.zip') as archive:
        for project in REPOS:
            subset = [row for row in inputs if row['project'] == project]
            rows, source = score_signal_cases(data, archive, subset, project)
            study['rows'].extend(rows)
            study['provenance'][project] = source
            print('Scored', project, sum(row['eligible'] for row in rows), 'of', len(subset), flush=True)
    (data / 'bfsig-six-results.json').write_text(json.dumps(study, indent=2))
    return study

# Native developer groups and developer-set scoring for standalone Truck-Factor.
def recover_truck_factor_groups(data, java, study):
    targets={}
    repos={}
    for r in study['rows']:
        assert r['eligible']
        key=r['project']
        targets.setdefault(key,set()).add(r['target'] or '.')
        repos[key]=r['repository']
    def execute(project):
        directory=data/'native'/project
        target_file=directory/'truckfactor-targets.txt'
        target_file.write_text('\n'.join(sorted(targets[project]))+'\n')
        result=directory/'truckfactor-target-results.tsv'
        with (directory/'truckfactor-target-run.log').open('w') as log:
            subprocess.run([java,'-Xmx1024m','-Dfile.encoding=UTF-8',
                            '-cp','target/gittruckfactor-1.0.jar:target/lib/*',
                            str(SCRIPT_DIR/'BfsigTruckFactor.java'),str(directory),repos[project],str(target_file),str(result)],
                           cwd=REPO_ROOT/'Truck-Factor/gittruckfactor',stdout=log,stderr=subprocess.STDOUT,check=True)
        actual=[line.split('\t')[1] for line in result.read_text().splitlines() if line.startswith('target\t')]
        assert len(actual)==len(targets[project]) and set(actual)==targets[project]
        print(project, len(actual), 'targets scored',flush=True)
    with concurrent.futures.ThreadPoolExecutor(3) as executor:
        list(executor.map(execute, sorted(targets)))

def score_truck_factor(data, study):
    labels={n:{login.casefold() for login in names.split()} for n,_,_,_,names in TARGETS}
    native={}
    accounts={}
    for p in study['provenance']:
        file=data/'native'/p/'truckfactor-target-results.tsv'
        group=None
        native[p]={}
        for line in file.read_text().splitlines():
            f=line.split('\t')
            if f[0]=='target':
                _,target,files,bf=f
                group={'files':int(files),'bf':int(bf),'developers':[]}
                native[p][target]=group
            else:
                assert f[0]=='developer' and group is not None
                group['developers'].append((base64.b64decode(f[1]).decode(),
                                            base64.b64decode(f[2]).decode(), f[3].split(',') if f[3] else []))
        assert all(len(g['developers'])==g['bf'] for g in native[p].values())

    proofs=data/'bfsig-truck-factor-alias-proofs.json'
    if not proofs.exists():
        proofs=REFERENCE/'bfsig-truck-factor-alias-proofs.json'
    verified_aliases=json.loads(proofs.read_text()) if proofs.exists() else []
    direct_file=data/'bfsig-truck-factor-direct-results.json'
    direct={(r['project'],r['target']):r for r in json.loads(direct_file.read_text())}
    archive_groups=collections.defaultdict(lambda:collections.defaultdict(dict))
    for project,scopes in native.items():
        for scoped in scopes.values():
            for name,email,shas in scoped['developers']:
                if shas:archive_groups[project][name][tuple(shas)]=email
    unresolved=[]
    out=[]
    for r in sorted(study['rows'],key=lambda row:row['row']):
        p=r['project']
        if p not in accounts:
            commits=parse_commits(data, p)
            registry,actors,display,_=profiles(p,commits,{})
            for proof in verified_aliases:
                if proof['project']!=p or proof['sha'] not in commits:continue
                real_name,address,*_=commits[proof['sha']]
                assert nkey(real_name)==nkey(proof['name'])
                actor_id=str(proof['id'])
                registry.email_ids[address.casefold()].add(actor_id)
                registry.username_ids[proof['login'].casefold()].add(actor_id)
                display[proof['id']]=proof['login']
            accounts[p]=(commits,registry,display)
        commits,registry,display=accounts[p]
        pred=native[p][r['target'] or '.']
        assert pred['files']==r['files'], (r['row'],pred['files'],r['files'])
        cli=direct[p,r['target'] or '.']
        bf=cli['bf']
        names=cli['developer_names']
        selected_groups={n:ss for n,_,ss in pred['developers']}
        for name in names:
            if name not in selected_groups:
                choices=archive_groups[p][name]
                if not choices:
                    named_proofs={r['sha'] for r in verified_aliases
                                  if r['project']==p and nkey(r['name'])==nkey(name)}
                    choices={tuple(ss):e for e,ss in ((e,ss) for _,e,ss in pred['developers'])
                             if named_proofs.intersection(ss)}
                selected_groups[name]=list(next(iter(choices))) if len(choices)==1 else []
        item={'survey_row':r['row'],'repository':r['repository'],'survey_target':r['survey_target'],
              'snapshot_target':r['target'] or 'Whole Project','native_files':pred['files'],
              'snapshot_sha':study['provenance'][p]['snapshot'],'reference_bf':r['label'],'truck_factor_bf':bf,
              'absolute_count_error':abs(bf-r['label']),
              'normalized_absolute_error':abs(bf-r['label'])/max(1,r['label'])}
        truth=labels.get(r['row'])
        if truth is not None:
            selected=[]
            known_ids=set()
            unclear=0
            no_hit_ambiguity=0
            for name in names:
                shas=selected_groups[name]
                members=set()
                by_account=collections.defaultdict(list)
                for sha in shas:
                    if sha not in commits:continue
                    real_name,addr,*_=commits[sha]
                    a=registry.resolve({'name':real_name,'email':addr})
                    if a:
                        members.add(a)
                        by_account[a].append(sha)
                known={k for k in members if k.startswith('github:')}
                if len(known)==1 and len(members)==1:
                    key=next(iter(known))
                    account=key.removeprefix('github:')
                    known_ids.add(account)
                    selected.append(display.get(int(account),key).casefold())
                else:
                    selected.append('[unresolved developer]')
                    unclear+=1
                    if members and known==members and not {
                        display.get(int(a.split(':')[1]),a).casefold() for a in known
                    } & truth:
                        no_hit_ambiguity+=1
                    unresolved.append({'row':r['row'],'project':p,'repository':r['repository'],'developer_name':name,
                                      'known_accounts':[display.get(int(a.split(':')[1]),a) for a in sorted(known)],
                                      'unresolved_groups':[[{'sha':sha,'name':commits[sha][0]}
                                                            for sha in sorted(ss,key=lambda sha:commits[sha][3],reverse=True)[:4]]
                                                           for k,ss in by_account.items() if k.startswith('email:')]})
            actual={a for a in selected if not a.startswith('[')}
            true_positive=len(actual&truth)
            n_selected=len(known_ids)+unclear
            total=n_selected+len(truth)
            low=2*true_positive/total
            high=2*min(len(truth),true_positive+unclear-no_hit_ambiguity)/total
            item.update(reference_github_accounts='; '.join(sorted(truth)),truck_factor_github_accounts='; '.join(selected),
                        unresolved_native_groups=unclear,unresolved_groups_with_uncertain_match=unclear-no_hit_ambiguity,developer_set_f1_lower=low,developer_set_f1_upper=high)
        out.append(item)
    assert len(out)==95 and sum('developer_set_f1_lower' in x for x in out)==8
    (data/'bfsig-truck-factor-scores.json').write_text(json.dumps(out,indent=2))
    (data/'bfsig-truck-factor-unresolved.json').write_text(json.dumps(unresolved,indent=2))
    verified=[r for r in out if 'developer_set_f1_lower' in r]
    print('Truck-Factor MAE',mean(r['absolute_count_error'] for r in out))
    print('Truck-Factor F1 bounds',mean(r['developer_set_f1_lower'] for r in verified),mean(r['developer_set_f1_upper'] for r in verified))
    for r in verified:
        print(r['survey_row'],r['snapshot_target'],r['truck_factor_bf'],r['truck_factor_github_accounts'],r['developer_set_f1_lower'],r['developer_set_f1_upper'])
    for item in unresolved:
        print(item['row'],item['developer_name'],item['known_accounts'],item['unresolved_groups'])
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="use cached public inputs without network access")
    parser.add_argument("--verify", action="store_true", help="compare all five result CSVs with the reference checksums")
    parser.add_argument("--data-dir", type=Path, default=WORK, help=f"input and intermediate-data directory (default: {WORK})")
    parser.add_argument("--output-dir", type=Path, default=OUTPUT, help=f"directory for result CSVs (default: {OUTPUT})")
    args = parser.parse_args()

    tool = REPO_ROOT / "Truck-Factor/gittruckfactor"
    jar = tool / "target/gittruckfactor-1.0.jar"
    if not jar.is_file():
        parser.error(f"Truck-Factor is not built at {jar}. See evaluation/bfsig/README.md.")
    try:
        java = java_executable()
    except ValueError as error:
        parser.error(str(error))
    print(f"Using Java at {java}", flush=True)

    data = args.data_dir.expanduser().resolve()
    output = args.output_dir.expanduser().resolve()
    data.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "REPOATLAS_ROOT": str(REPO_ROOT),
        "BFSIG_DATA_DIR": str(data),
        "BFSIG_OUTPUT_DIR": str(output),
        "GTF_JAVA": java,
    }
    offline = ["--offline"] if args.offline else []

    print("\nCheck cached GitHub events" if args.offline else "\nCollect public GitHub event extracts", flush=True)
    fetch_github_events(data, offline=args.offline)

    print("\nPrepare the pinned BFSig sources and native file lists", flush=True)
    result = subprocess.run([sys.executable, str(SCRIPT_DIR / "prepare_bfsig_inputs.py"), *offline],
                            cwd=REPO_ROOT, env=env)
    if result.returncode:
        print("BFSig step failed: prepare the pinned sources and native file lists.", file=sys.stderr)
        raise SystemExit(result.returncode)

    print("\nCompare commits with commits plus PR reviews", flush=True)
    rows, provenance = evaluate_review_ablation(data)
    exact_paths, _ = evaluate_review_ablation(data, allow_renames=False)
    same_second, _ = evaluate_review_ablation(data, max_delay=0)
    write_review_ablation(output, rows, provenance, exact_paths, same_second)

    print("\nRun the six-signal ablation and load the BFSig baseline", flush=True)
    study = run_six_signal_ablation(data)
    print("\nExport the six-signal results", flush=True)
    write_six_signal_results(output, study)

    print("\nRecover Truck-Factor developer groups", flush=True)
    recover_truck_factor_groups(data, java, study)
    print("\nRun the standalone Truck-Factor CLI", flush=True)
    run_direct_truckfactor(data, java, study)
    print("\nScore standalone Truck-Factor predictions", flush=True)
    scores = score_truck_factor(data, study)
    print("\nExport the paired comparison", flush=True)
    write_truckfactor_comparison(output, scores, study)
    if args.verify:
        verify_results(output)
    print(f"\nBFSig results saved to {output}")


if __name__ == "__main__":
    main()
