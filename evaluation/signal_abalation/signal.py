"""RQ2 dashboard and file-level signal ablation, evidence, reports, and replay."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import hashlib
import io
from itertools import combinations
import json
import math
import os
from pathlib import Path
import shutil
import sys
import tempfile
import zipfile

from api.server import ACTIVITY_FIELDS, DEFAULT_WEIGHTS, bus_factor, weighted_entries
from data_preprocessing.project_evidence import timestamp
from evaluation.bus_factor.knowledge import (
    average, implementation, interval, parse_raw_log, remove, tracked, unquote, verify_inline,
)
from evaluation.bus_factor.reference import (
    command, coverage, date, f1_interval, git, java_executable, map_selection, mean,
    reconstruct, resolve_reference, run_baseline, selection_metrics, write_csv,
)
from evaluation.bus_factor.source_compat import current_path


# Paths, serialization, and protocol

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT/'results/evaluation/rq2_signal_ablation_v1'
HIST = ROOT/'results/evaluation/reference_comparison_v1'
ANCHOR = ROOT/'results/evaluation/knowledge_coverage_v1'
TOOL = ROOT/'Truck-Factor/gittruckfactor'
CHANNELS = ('main_commits','prs_opened','prs_closed','reviews','pr_comments','issue_comments')
LABELS = dict(zip(CHANNELS, ('Commits','PRs opened','PRs closed','Reviews','PR comments','Issue comments')))
POLICIES = ('strict','exploratory')
SETTINGS = {
    'version':'rq2-signal-ablation-v1','channels':list(CHANNELS),
    'minimum_units':2,'relative_strength':0.5,'strength':'log1p(units)/log1p(max human units), per channel/file',
    'units':'distinct commits, PRs, or issues per actor/file; repeated discussion deduplicated by parent',
    'singleton':'existing exactly-one-human-implementation-commit file exception only',
    'ownership':'OR of separately qualified channels; no activity-weight sum',
    'stop':'remaining covered native eligible files < 50%; denominator fixed',
    'strict':'verified event-time file scope; administrative/role evidence remains a declared knowledge proxy',
    'exploratory':'surviving parent PR file exposure bounded by cutoff; linked issues need dated proof',
    'primary_date':'month_midpoint','seed':3060,'bootstrap_resamples':2000,
    'accuracy':'paired repository macro F1; precision/recall/exact set; native count MAE/exact count',
    'unlabeled':'prediction sensitivity only; never infer accuracy from agreement or large changes',
    'missing':'incomplete enabled evidence unavailable; structurally unscoped distinct from collection failure',
    'claims':'exploratory; historical benchmark already informed design; no signal tuning or significance claim',
    'model_calls':0,
}

def read(path):
    return json.loads(Path(path).read_text())

def sha(path):
    h=hashlib.sha256()
    with current_path(path).open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
    return h.hexdigest()

def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False).encode()).hexdigest()

def save(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix(path.suffix+'.tmp')
    temp.write_text(json.dumps(value,indent=2,ensure_ascii=False,allow_nan=False)+'\n');temp.replace(path)

def csv_file(path,rows):
    fields=list(dict.fromkeys(k for r in rows for k in r))
    with Path(path).open('w',newline='') as f:
        w=csv.DictWriter(f,fields);w.writeheader()
        for r in rows:w.writerow({k:json.dumps(v,ensure_ascii=False) if isinstance(v,(dict,list)) else v for k,v in r.items()})

def sources():
    paths = [Path(__file__)]
    paths += [ROOT/'repo_selection/github.py',ROOT/'repo_selection/selection.py']
    return {str(p.relative_to(ROOT)):sha(p) for p in sorted(paths)}

def freeze():
    OUTPUT.mkdir(parents=True,exist_ok=True)
    inputs={str(p.relative_to(ROOT)):sha(p) for p in (ROOT/'dataset/evaluation_cohorts/cohort_30.json',HIST/'reference_manifest.json',HIST/'recovery_ledger.json',ANCHOR/'audit_scope.json')}
    protocol={'settings':SETTINGS,'catalogs':inputs}
    path=OUTPUT/'protocol.json'
    if path.exists() and read(path)!=protocol:raise ValueError('RQ2 frozen protocol differs; use a new study version')
    if not path.exists():save(path,protocol)
    analysis={'primary':'full versus six leave-one-out models and six signal-alone models',
        'configurations':CONFIGS,'secondary_additions':ADDITIONS,
        'secondary_reason':'Paired commits-plus-one-signal diagnostics remain useful when full six-channel scope is unavailable; not a replacement primary ranking',
        'frozen_before_full_accuracy_run':True}
    path=OUTPUT/'analysis_plan.json'
    if path.exists() and read(path)!=analysis:raise ValueError('RQ2 analysis matrix changed; use a new study version')
    if not path.exists():save(path,analysis)
    return protocol


# Signal qualification and scoring

CONFIGS={'full':list(CHANNELS),**{'only_'+c:[c] for c in CHANNELS},
         **{'without_'+c:[x for x in CHANNELS if x!=c] for c in CHANNELS},
         'commits_plus_pr_open':['main_commits','prs_opened'],
         'without_merged_closures':list(CHANNELS),'without_unmerged_closures':list(CHANNELS),
         'approved_reviews_only':list(CHANNELS)}
ADDITIONS={c:('commits_plus_pr_open' if c=='prs_opened' else 'commits_plus_'+c) for c in CHANNELS if c!='main_commits'}
CONFIGS.update({name:['main_commits',c] for c,name in ADDITIONS.items()})

def event_key(event):
    return event['channel'],str(event['event_id'])

def deduplicate(events):
    seen={}
    for event in events:
        key=event_key(event)
        if key in seen and seen[key]!=event:raise ValueError('Conflicting typed event: '+str(key))
        seen[key]=event
    return [seen[k] for k in sorted(seen)]

def units(events,files,actors,policy,config='full'):
    result={c:defaultdict(lambda:defaultdict(set)) for c in CHANNELS}
    for e in events:
        actor=e['actor']
        if actor not in actors or actors[actor].get('is_bot') is True:continue
        if config=='without_merged_closures' and e['channel']=='prs_closed' and e['subtype']=='merged':continue
        if config=='without_unmerged_closures' and e['channel']=='prs_closed' and e['subtype']=='closed_unmerged':continue
        if config=='approved_reviews_only' and e['channel']=='reviews' and e['subtype']!='APPROVED':continue
        for path in e[policy+'_files']:
            if path in files:result[e['channel']][path][actor].add(e['unit_id'])
    return {c:{p:{a:sorted(ids) for a,ids in people.items()} for p,people in paths.items()} for c,paths in result.items()}

def qualify_channels(files,counts,actors,maxima=None,singleton_files=None):
    qualified={};strengths={};maxima=maxima or {c:{p:max(map(len,people.values()),default=0) for p,people in counts[c].items()} for c in CHANNELS}
    singleton_files=singleton_files if singleton_files is not None else {
        p for p,people in counts['main_commits'].items() if len(people)==1 and len(set().union(*(set(v) for v in people.values())))==1}
    for c in CHANNELS:
        qualified[c]={};strengths[c]={}
        for p,people in counts[c].items():
            if p not in files:continue
            m=maxima[c].get(p,0);entries={}
            for a,ids in people.items():
                if a not in actors or actors[a].get('is_bot') is True:continue
                n=len(set(ids));strength=math.log1p(n)/math.log1p(m) if m else 0
                if (n>=2 or c=='main_commits' and p in singleton_files and n==1) and strength>=.5:
                    entries[a]={'units':n,'strength':strength}
            if entries:qualified[c][p]=sorted(entries);strengths[c][p]=entries
    return qualified,strengths,maxima,singleton_files

def combine(files,qualified,enabled):
    return {p:{'owners':sorted(set().union(*(set(qualified[c].get(p,[])) for c in enabled)))} for p in files}

def evaluate(data):
    files=data['files'];actors=data['actors'];result={'configurations':{},'qualifications':{},'overlap':[]}
    for policy in ('strict','exploratory'):
        base=units(data['events'],set(files),actors,policy)
        qualified,strengths,maxima,singletons=qualify_channels(files,base,actors)
        result['qualifications'][policy]={'counts':base,'qualified':qualified,'strengths':strengths,'maxima':maxima}
        owner_pairs={c:{(p,a) for p,ids in qualified[c].items() for a in ids} for c in CHANNELS}
        for a,b in combinations(CHANNELS,2):
            union=owner_pairs[a]|owner_pairs[b];intersection=owner_pairs[a]&owner_pairs[b]
            result['overlap'].append({'policy':policy,'first':a,'second':b,'shared_pairs':len(intersection),
                'union_pairs':len(union),'jaccard':len(intersection)/len(union) if union else 1.,'both_empty':not union})
        configs=dict(CONFIGS)
        available=[c for c in CHANNELS if data['availability'][policy][c]['complete']]
        configs['maximal_estimable_subset']=available
        cache={}
        for name,enabled in configs.items():
            q=qualified
            if name in ('without_merged_closures','without_unmerged_closures','approved_reviews_only'):
                q=qualify_channels(files,units(data['events'],set(files),actors,policy,name),actors,maxima,singletons)[0]
            missing={c:data['availability'][policy][c] for c in enabled if not data['availability'][policy][c]['complete']}
            owners=combine(files,q,enabled);key=digest(owners)
            if key not in cache:
                selection=remove(owners);selection.pop('qualified_owners',None);cache[key]=selection
            selection=cache[key]
            eligible=bool(enabled) and not missing
            if data['cohort']=='historical':
                metric=selection_metrics(selection,data['reference'],data['numeric_label'])
            else:
                ids=sorted({a for u in selection['units'] for a in u['actor_ids']})
                metric={'selected_actor_ids':ids,'selected_person_ids':ids,'selected_person_count':None if any(a.startswith('email:') for a in ids) else len(ids),'developer_eligible':False,'developer_reason':'no_independent_reference','native_bus_factor':selection['native_bus_factor']}
            metric.update(method_eligible=eligible,numeric_eligible=eligible and data['cohort']=='historical')
            if not eligible:metric.update(developer_eligible=False,developer_reason='missing_enabled_evidence')
            result['configurations'][policy+'/'+name]={'enabled_channels':enabled,'eligible':eligible,'unavailable':missing,
                'selection':selection,'metrics':metric,'ownership_sha256':key,
                'qualified_owner_pairs':sum(len(v['owners']) for v in owners.values())}
    return result

def change(first,second):
    a,b=set(first['metrics']['selected_actor_ids']),set(second['metrics']['selected_actor_ids'])
    union=a|b;resolved=not any(x.startswith('email:') for x in union)
    j=len(a&b)/len(union) if union else 1.
    return {'jaccard':j if resolved else None,'actor_jaccard':j,'resolved_identity_sets':resolved,
        'both_empty':not union,'added':sorted(b-a),'removed':sorted(a-b),'changed':a!=b,
        'factor_delta':second['selection']['native_bus_factor']-first['selection']['native_bus_factor'],
        'owner_pairs_delta':second['qualified_owner_pairs']-first['qualified_owner_pairs'],
        'initial_coverage_delta':second['selection']['initial_coverage']-first['selection']['initial_coverage']}


# Evidence recovery and preparation

def specifications():
    refs=read(HIST/'reference_manifest.json');ledger=read(HIST/'recovery_ledger.json');result=[]
    for row in refs['repositories']:
        bundle=ledger[row['name']]
        result.append({'name':row['name'],'repository':bundle.get('repository',row['repository']),'cohort':'historical','reference_row':row,
            'status':bundle['status'],'reason':bundle.get('error') or bundle.get('reason'),
            **({k:bundle[k] for k in ('raw_path','side_path','checkout','runs')} if bundle['status']=='complete' else {})})
    for row in read(ROOT/'dataset/evaluation_cohorts/cohort_30.json')['projects']:
        name=row['name'];result.append({'name':name,'repository':row['github_repository'],'cohort':'collected_30','status':'complete',
            'raw_path':str(ROOT/'dataset/output'/(name+'.json')),'side_path':str(ROOT/'dataset/enrichment'/(name+'.json')),
            'checkout':str(ROOT/'dataset/cohort_checkouts'/name),
            'runs':[{'label':'catalog_cutoff','snapshot':row['selected_commit'],'cutoff':row['cutoff'],'class':'collected_pinned'}]})
    if len(result)!=64 or len({r['name'] for r in result})!=64:raise ValueError('Expected distinct 34+30 repository catalogs')
    return result


def inventory():
    freeze();rows=[]
    for s in specifications():
        row={k:s.get(k) for k in ('name','repository','cohort','status','reason')}
        row['runs']=len(s.get('runs',[]));row['missing_inputs']=[k for k in ('raw_path','side_path','checkout') if s['status']=='complete' and not Path(s[k]).exists()]
        if row['missing_inputs']:row.update(status='blocked',reason='Missing '+','.join(row['missing_inputs']))
        rows.append(row)
    save(OUTPUT/'inventory.json',rows)
    return rows


def raw_inputs(spec):
    raw,side=read(spec['raw_path']),read(spec['side_path'])
    coverage(raw,side,sha(spec['raw_path']))
    if raw['metadata']['repository'].casefold()!=spec['repository'].casefold():raise ValueError('Repository identity differs')
    rich_path=ROOT/'dataset/output'/(spec['name']+'.json')
    rich=read(rich_path) if rich_path.is_file() and rich_path.resolve()!=Path(spec['raw_path']).resolve() else raw
    if rich.get('metadata',{}).get('repository',spec['repository']).casefold()!=spec['repository'].casefold():
        raise ValueError('Supplemental original export repository differs')
    sources={spec[k]:sha(spec[k]) for k in ('raw_path','side_path')}
    if rich_path.is_file():sources[str(rich_path)]=sha(rich_path)
    return raw,side,rich,sources


def preparation_identity(spec, sources):
    recovered={}
    for folder in ('recovery','closure_recovery','proposal_recovery'):
        path=OUTPUT/folder/(spec['name']+'.json')
        recovered[folder]=sha(path) if path.is_file() else None
    return digest([spec,sources,recovered,sha(Path(__file__))])


def verify_inline_sources(spec,recovery):
    """Replay recovered inline records from the retained API pages and old proofs."""
    from urllib.parse import urlencode
    from evaluation.reference_sources import digest as cache_digest
    comments={};sources={};old=ANCHOR/'reviews'/(spec['name']+'.json')
    if old.is_file():
        sources[str(old)]=sha(old)
        for row in read(old).get('rows',[]):
            for c in row.get('comments',[]):comments[c['id']]=c
    cutoff=max(date(r['cutoff']) for r in spec['runs'])
    for request in recovery.get('pages_requested',[]):
        path,page=request.rsplit('?page=',1)
        url='https://api.github.com'+path+'?'+urlencode({'sort':'created','direction':'asc','per_page':100,'page':int(page)})
        source=OUTPUT/'api_cache'/(cache_digest(url)+'.json')
        if not source.is_file():raise ValueError('Recovered inline API source is missing')
        sources[str(source)]=sha(source)
        for c in read(source):
            if timestamp(c.get('created_at')) and date(c['created_at'])<=cutoff:comments[c['id']]=c
    if sorted(comments.values(),key=lambda c:c['id'])!=recovery['inline_comments']:
        raise ValueError('Recovered inline records differ from pinned source responses')
    return sources


def recover_one(spec,network=False):
    """Recover inline proof once per repository, not one request per review."""
    from evaluation.reference_sources import API
    from http.client import IncompleteRead
    import json,time
    class ResumableAPI(API):
        def get(self,path,**params):
            for attempt in range(3):
                try:return super().get(path,**params)
                except (IncompleteRead,json.JSONDecodeError):
                    if attempt==2:raise ValueError('Incomplete response after retries: '+path) from None
                    time.sleep(attempt+1)
    raw,side,rich,sources=raw_inputs(spec)
    cutoff=max(date(r['cutoff']) for r in spec['runs'])
    reviews=[r for p in side['prs'] for r in p['reviews'] if date(r['submitted_at'])<=cutoff]
    old=ANCHOR/'reviews'/(spec['name']+'.json');comments={};errors=[]
    if old.is_file():
        sources[str(old)]=sha(old)
        for row in read(old).get('rows',[]):
            for c in row.get('comments',[]):comments[c['id']]=c
    path=OUTPUT/'recovery'/(spec['name']+'.json')
    previous=read(path) if path.is_file() else {}
    if previous.get('source_identity')==digest(sources) and previous.get('inline_collection_complete'):
        return previous
    comments.update({c['id']:c for c in previous.get('inline_comments',[])})
    complete=not reviews
    api=ResumableAPI(OUTPUT/'api_cache');fetched=[]
    if reviews and network:
        try:
            page=1
            while True:
                batch=api.get('/repos/'+spec['repository']+'/pulls/comments',sort='created',direction='asc',per_page=100,page=page)
                if not isinstance(batch,list):raise ValueError('Expected inline comment list')
                fetched.append('/repos/'+spec['repository']+'/pulls/comments?page='+str(page))
                for c in batch:
                    if timestamp(c.get('created_at')) and date(c['created_at'])<=cutoff:comments[c['id']]=c
                if len(batch)<100 or any(timestamp(c.get('created_at')) and date(c['created_at'])>cutoff for c in batch):
                    complete=True;break
                page+=1
                if page%10==0:print(spec['name'],'inline recovery pages',page,flush=True)
        except (ValueError,OSError) as e:errors.append(str(e)[:350])
    elif reviews:
        errors.append('Network recovery not attempted; existing inline proofs retained')
    # Supplemental PR commit lists are possible exposure, never an opening-time patch.
    prs={p['number']:p for p in rich['prs']};current={p['number']:p for p in raw['prs']}
    extra={};missing=[p for n,p in current.items() if not p.get('commits') and not prs.get(n,{}).get('commits')]
    if missing and network:
        for p in missing:
            if date(p['created_at'])>cutoff:continue
            try:
                commits=[];page=1
                while True:
                    batch=api.get('/repos/'+spec['repository']+'/pulls/'+str(p['number'])+'/commits',per_page=100,page=page)
                    if not isinstance(batch,list):raise ValueError('Expected PR commit list')
                    commits.extend(batch)
                    if len(batch)<100:break
                    page+=1
                # API lists cap at 250 commits; do not silently call that complete.
                if len(commits)>=250:raise ValueError('PR commit API cap requires independent completeness proof')
                lookup={c['commit_hash']:c for c in raw['commits']}
                detailed=[]
                for c in commits:
                    if c['sha'] in lookup:detailed.append(lookup[c['sha']])
                    else:
                        detail=api.get('/repos/'+spec['repository']+'/commits/'+c['sha'])
                        if len(detail.get('files',[]))>=300:raise ValueError('Commit file listing may be capped')
                        detailed.append(detail)
                extra[str(p['number'])]=detailed
            except (ValueError,OSError) as e:errors.append('PR '+str(p['number'])+': '+str(e)[:250])
    result={'repository':spec['repository'],'source_identity':digest(sources),'sources':sources,
        'inline_collection_complete':complete,'inline_comments':sorted(comments.values(),key=lambda c:c['id']),
        'review_events':len(reviews),'recovered_pr_commits':extra,'errors':errors,'pages_requested':fetched,
        'historical_open_patch':'not recoverable from current PR file listings',
        'knowledge_limitation':'administrative PR actions and generic discussion have no independent expertise proof'}
    save(path,result);print(spec['name'],'recovery',len(comments),'inline comments; complete',complete,'errors',len(errors),flush=True)
    return result


def recover(network=False,workers=3,only=None):
    freeze();rows=[]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs={pool.submit(recover_one,s,network):s for s in specifications() if s['status']=='complete' and (only is None or s['name']==only)}
        for f in as_completed(jobs):
            s=jobs[f]
            try:r=f.result();rows.append({'name':s['name'],'inline_complete':r['inline_collection_complete'],'errors':r['errors']})
            except Exception as e:rows.append({'name':s['name'],'status':'failed','error':str(e)[:500]})
    previous=read(OUTPUT/'recovery_status.json') if (OUTPUT/'recovery_status.json').is_file() else []
    merged={r['name']:r for r in previous};merged.update({r['name']:r for r in rows})
    save(OUTPUT/'recovery_status.json',sorted(merged.values(),key=lambda r:r['name']))
    return rows


def recover_closures_one(spec):
    """Fetch immutable merge commit IDs in batches; administrative closes stay unknown."""
    from repo_selection.github import GraphQLGitHub
    raw,side,rich,sources=raw_inputs(spec);cutoff=max(date(r['cutoff']) for r in spec['runs'])
    eligible=[p for p in side['prs'] if p.get('merged_at') and date(p['merged_at'])<=cutoff]
    output=OUTPUT/'closure_recovery'/(spec['name']+'.json')
    if output.is_file() and read(output).get('source_identity')==digest(sources) and not read(output)['errors']:return read(output)
    api=GraphQLGitHub(OUTPUT/'scope_api_cache');rows=[];errors=[];cache_sources={}
    owner,name=spec['repository'].split('/')
    for start in range(0,len(eligible),40):
        batch=eligible[start:start+40]
        query='query { repository(owner:'+__import__('json').dumps(owner)+',name:'+__import__('json').dumps(name)+') {'+' '.join(
            'p'+str(p['number'])+':pullRequest(number:'+str(p['number'])+'){ databaseId number mergedAt mergeCommit { oid } }' for p in batch)+'} }'
        try:
            response=api.graphql(query,{})
            import hashlib,json
            key=hashlib.sha256(json.dumps({'query':query,'variables':{}},sort_keys=True).encode()).hexdigest()
            cache=OUTPUT/'scope_api_cache'/('graphql-'+key+'.json');cache_sources[str(cache)]=sha(cache)
            for p in batch:
                r=response['repository'].get('p'+str(p['number']))
                if not r or r['databaseId']!=(p.get('github_pr_id') or p['id']) or not r.get('mergedAt') or date(r['mergedAt'])!=date(p['merged_at']):
                    errors.append({'pr':p['number'],'reason':'merge_identity_or_date_differs'});continue
                if r.get('mergeCommit'):rows.append({'number':p['number'],'pr_id':p['id'],'merged_at':r['mergedAt'],'commit':r['mergeCommit']['oid']})
            if start%200==0:print(spec['name'],'closure proof batches',start//40+1,flush=True)
        except (ValueError,OSError) as e:
            errors.append({'batch':start,'reason':str(e)[:500]})
    result={'source_identity':digest(sources),'sources':sources,'api_sources':cache_sources,'merges':rows,'errors':errors,
        'scope':'native merge integration commit patch; does not infer opening-time head or expertise'}
    save(output,result);print(spec['name'],'merge commit proofs',len(rows),'errors',len(errors),flush=True);return result


def recover_closures(workers=3):
    from dotenv import load_dotenv
    load_dotenv(ROOT/'.env')
    rows=[]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs={pool.submit(recover_closures_one,s):s for s in specifications() if s['status']=='complete'}
        for f in as_completed(jobs):
            s=jobs[f]
            try:r=f.result();rows.append({'name':s['name'],'merge_proofs':len(r['merges']),'errors':r['errors']})
            except Exception as e:rows.append({'name':s['name'],'errors':[str(e)[:500]]})
    save(OUTPUT/'closure_recovery_status.json',sorted(rows,key=lambda r:r['name']))
    return rows


def recover_proposals_one(spec):
    """Recover missing historical constituent IDs; resolve their files from local Git."""
    from repo_selection.github import GraphQLGitHub
    import hashlib,json
    raw,side,rich,sources=raw_inputs(spec);cutoff=max(date(r['cutoff']) for r in spec['runs'])
    original={p['number']:p for p in rich['prs']}
    missing=[p for p in raw['prs'] if date(p['created_at'])<=cutoff and not proposal_scope(p if p.get('commits') else original.get(p['number'],p),cutoff)[1]]
    output=OUTPUT/'proposal_recovery'/(spec['name']+'.json')
    if output.is_file() and read(output).get('source_identity')==digest(sources) and not read(output)['errors']:return read(output)
    owner,name=spec['repository'].split('/');api=GraphQLGitHub(OUTPUT/'scope_api_cache');rows={};errors=[];cache_sources={}
    def request(query):
        response=api.graphql(query,{})
        key=hashlib.sha256(json.dumps({'query':query,'variables':{}},sort_keys=True).encode()).hexdigest()
        path=OUTPUT/'scope_api_cache'/('graphql-'+key+'.json');cache_sources[str(path)]=sha(path);return response
    for start in range(0,len(missing),20):
        batch=missing[start:start+20]
        fields='databaseId number createdAt commits(first:100) { totalCount pageInfo { hasNextPage endCursor } nodes { commit { oid authoredDate committedDate } } }'
        query='query { repository(owner:'+json.dumps(owner)+',name:'+json.dumps(name)+') {'+' '.join('p'+str(p['number'])+':pullRequest(number:'+str(p['number'])+'){'+fields+'}' for p in batch)+'} }'
        try:
            response=request(query)['repository']
            for p in batch:
                item=response.get('p'+str(p['number']))
                if not item or item['databaseId']!=p['id'] or date(item['createdAt'])!=date(p['created_at']):
                    errors.append({'pr':p['number'],'reason':'PR identity differs'});continue
                connection=item['commits'];commits=[n['commit'] for n in connection['nodes']]
                while connection['pageInfo']['hasNextPage']:
                    query2='query { repository(owner:'+json.dumps(owner)+',name:'+json.dumps(name)+'){ pullRequest(number:'+str(p['number'])+'){ commits(first:100,after:'+json.dumps(connection['pageInfo']['endCursor'])+'){ totalCount pageInfo { hasNextPage endCursor } nodes { commit { oid authoredDate committedDate } } } } } }'
                    connection=request(query2)['repository']['pullRequest']['commits'];commits.extend(n['commit'] for n in connection['nodes'])
                if len(commits)!=item['commits']['totalCount'] or len({c['oid'] for c in commits})!=len(commits):raise ValueError('PR commit connection population differs')
                rows[str(p['number'])]={'pr_id':p['id'],'commits':commits,'complete':True}
            if start%200==0:print(spec['name'],'proposal scope batches',start//20+1,flush=True)
        except (ValueError,OSError) as e:errors.append({'batch':start,'reason':str(e)[:400]})
    result={'source_identity':digest(sources),'sources':sources,'api_sources':cache_sources,'prs':rows,'errors':errors,
        'scope':'surviving PR constituent commits; retrospective possible exposure, never opening-time patch proof'}
    save(output,result);print(spec['name'],'proposal scopes',len(rows),'errors',len(errors),flush=True);return result


def recover_proposals(workers=3):
    from dotenv import load_dotenv
    load_dotenv(ROOT/'.env');rows=[]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs={pool.submit(recover_proposals_one,s):s for s in specifications() if s['status']=='complete'}
        for f in as_completed(jobs):
            s=jobs[f]
            try:r=f.result();rows.append({'name':s['name'],'prs':len(r['prs']),'errors':r['errors']})
            except Exception as e:rows.append({'name':s['name'],'errors':[str(e)[:400]]})
    save(OUTPUT/'proposal_recovery_status.json',sorted(rows,key=lambda r:r['name']))
    return rows


def load_history(spec):
    """Reachable implementation plus locally available PR-only commit diffs."""
    import subprocess
    tip=max(spec['runs'],key=lambda r:r['cutoff'])['snapshot'];checkout=Path(spec['checkout'])
    data=git(checkout,'log','--no-merges','--root','--raw','--no-abbrev','--no-renames','-z','--format=COMMIT%x00%H%x00',tip,'--')
    history={'events':parse_raw_log(data),'merge_events':{},'merge_parents':{}}
    closure_path=OUTPUT/'closure_recovery'/(spec['name']+'.json')
    if closure_path.is_file():
        reachable=set(git(checkout,'rev-list',tip).decode().splitlines())
        identifiers=sorted({p['commit'] for p in read(closure_path)['merges']}&reachable)
        for start in range(0,len(identifiers),200):
            batch=identifiers[start:start+200]
            log=git(checkout,'log','--no-walk','--raw','--diff-merges=first-parent','--root','--no-abbrev','--no-renames','-z','--format=COMMIT%x00%H%x00',*batch,'--')
            history['merge_events'].update(parse_raw_log(log))
            parents=git(checkout,'log','--no-walk','--format=%H%x09%P',*batch,'--').decode()
            for line in parents.splitlines():
                identifier,parent=line.split('\t',1);history['merge_parents'][identifier]=parent.split()
    path=OUTPUT/'proposal_recovery'/(spec['name']+'.json')
    if path.is_file():
        identifiers=sorted({c['oid'] for p in read(path)['prs'].values() for c in p['commits']}-history['events'].keys())
        if identifiers:
            check=subprocess.run(['git','-C',str(checkout),'cat-file','--batch-check=%(objectname) %(objecttype)'],input='\n'.join(identifiers)+'\n',text=True,capture_output=True,check=True)
            present=[line.split()[0] for line in check.stdout.splitlines() if line.endswith(' commit')]
            for start in range(0,len(present),200):
                log=git(checkout,'log','--no-walk','--no-merges','--root','--raw','--no-abbrev','--no-renames','-z','--format=COMMIT%x00%H%x00',*present[start:start+200],'--')
                history['events'].update(parse_raw_log(log))
    return history


def native_files(spec,run,evidence):
    """Reuse pinned historical scope; extract the identical Java scope for 30."""
    if spec['cohort']=='historical':
        p=ANCHOR/'evidence'/spec['name']/(run['label']+'.json');old=read(p)
        if old['run']!=run or old['actors']!=evidence.identities.actors:raise ValueError('Original anchor snapshot/identity differs')
        return old['manifest']['files'],old['comparators']['truck_factor'],{str(p):sha(p)}
    comparison=ROOT/'dataset/comparisons'/spec['name']/(run['snapshot']+'.json')
    original=read(comparison);baseline=original['truck_factor'];sources={str(comparison):sha(comparison)}
    from api.truck_factor import tool_fingerprint,parse_output
    compatible=baseline.get('status')=='completed' and baseline['identity']['snapshot']==run['snapshot'] and baseline['identity']['tool_sha256']==tool_fingerprint(TOOL) and baseline['configuration']==(TOOL/'config.properties').read_text()
    logs=ROOT/'dataset/truck_factor'/spec['name']/run['snapshot']/'stdout.txt'
    if compatible and logs.is_file():
        parsed=parse_output(logs.read_text())
        if any(baseline.get(k)!=v for k,v in parsed.items()):raise ValueError('Saved native output differs')
        sources[str(logs)]=sha(logs);baseline={**baseline,'cache_key':'retained-'+sha(comparison)}
    else:
        baseline=run_baseline(Path(spec['checkout']),spec['repository'],run['snapshot'],TOOL,OUTPUT/'baseline_cache')
        if baseline['status']!='completed':raise ValueError('Native baseline failed')
    path=OUTPUT/'native_manifests'/spec['name']/(run['snapshot']+'.json')
    if path.is_file():manifest=read(path)
    else:
        with tempfile.TemporaryDirectory(prefix='repoatlas-rq2-manifest-') as tmp:
            isolated=Path(tmp)/'checkout';listing=Path(tmp)/'files.txt'
            command(['git','-c','core.hooksPath=/dev/null','clone','--quiet','--shared','--no-checkout','--',spec['checkout'],str(isolated)])
            command(['git','-C',str(isolated),'-c','core.hooksPath=/dev/null','checkout','--quiet','--detach',run['snapshot']])
            command(['bash','-e','commit_log_script.sh',str(isolated)],cwd=TOOL/'scripts',timeout=900)
            command([java_executable(),'-Dstdout.encoding=UTF-8','-Dstderr.encoding=UTF-8','-cp',str(TOOL/'target/gittruckfactor-1.0.jar')+':'+str(TOOL/'target/lib/*'),str(ROOT/'evaluation/bus_factor/KnowledgeManifest.java'),str(isolated),spec['repository'],str(listing)],cwd=TOOL,timeout=900)
            files=sorted(unquote(p) for p in listing.read_text().splitlines())
        if not files or len(set(files))!=len(files):raise ValueError('Empty or duplicate native file scope')
        manifest={'snapshot':run['snapshot'],'files':files,'helper_sha256':sha(ROOT/'evaluation/bus_factor/KnowledgeManifest.java'),'tool_sha256':tool_fingerprint(TOOL)}
        save(path,manifest)
    if manifest['snapshot']!=run['snapshot'] or manifest['helper_sha256']!=sha(ROOT/'evaluation/bus_factor/KnowledgeManifest.java') or manifest['tool_sha256']!=tool_fingerprint(TOOL):raise ValueError('Native manifest fingerprint differs')
    files=manifest['files']
    if not set(files)<=set(tracked(Path(spec['checkout']),run['snapshot'])):raise ValueError('Native files outside Git tree')
    for d in baseline['developers']:
        if abs(100*d['files']/len(files)-d['file_percentage'])>.00501:raise ValueError('Native file denominator differs')
    selection=map_selection(baseline,evidence,Path(spec['checkout']),run['snapshot'],spec['repository'],TOOL/'repo_info/alias.txt')
    sources[str(path)]=sha(path)
    return files,selection,sources


def commit_paths(commit):
    return {c.get('file',c.get('filename')) for c in commit.get('changes',commit.get('files',[])) if c.get('file',c.get('filename'))}


def proposal_scope(pr,cutoff):
    """Observed constituent union; both clocks bounded, never strict proof."""
    paths=set();valid=0
    for c in pr.get('commits',[]):
        nested=c.get('commit',{});a=c.get('author_date') or nested.get('author',{}).get('date');b=c.get('committer_date') or nested.get('committer',{}).get('date')
        if timestamp(a) and timestamp(b) and date(a)<=cutoff and date(b)<=cutoff:
            paths.update(commit_paths(c));valid+=1
    return paths,valid


def dated_issue_links(prs,repository,cutoff):
    links=defaultdict(set)
    for p in prs:
        for e in sorted(p.get('timeline_events',[]),key=lambda e:e.get('createdAt') or e.get('created_at') or ''):
            created=e.get('createdAt') or e.get('created_at')
            if not timestamp(created) or date(created)>cutoff:continue
            kind=e.get('__typename') or e.get('event')
            if kind not in ('CrossReferencedEvent','ConnectedEvent','DisconnectedEvent','cross-referenced','connected','disconnected'):continue
            for issue in (e.get('source') or {},e.get('target') or {}):
                if issue.get('__typename')=='Issue' and (issue.get('repository') or {}).get('nameWithOwner','').casefold()==repository.casefold():
                    key=str(issue.get('databaseId'))
                    if kind in ('DisconnectedEvent','disconnected'):links[key].discard(p['id'])
                    else:links[key].add(p['id'])
    return links


def build_case(spec,run,raw,side,rich,recovery,sources,history):
    cutoff=date(run['cutoff']);checkout=Path(spec['checkout']);reachable=set(git(checkout,'rev-list',run['snapshot']).decode().splitlines())
    evidence=reconstruct(raw,side,run['snapshot'],reachable,run['cutoff'])
    if spec['cohort']!='historical' and (raw['metadata']['snapshot_sha']!=run['snapshot'] or date(raw['metadata']['cutoff'])!=cutoff):
        raise ValueError('Collected export does not match catalog snapshot/cutoff')
    files,baseline,native_sources=native_files(spec,run,evidence);file_set=set(files)
    impl,diagnostics=implementation(evidence,history,file_set)
    events=[];bycommit=defaultdict(lambda:defaultdict(set))
    for p,actors in impl.items():
        for a,ids in actors.items():
            for identifier in ids:bycommit[identifier][a].add(p)
    dates={c['commit_hash']:c['author_date'] for c in evidence.raw['commits']}
    for identifier,actors in bycommit.items():
        for actor,paths in actors.items():events.append({'channel':'main_commits','event_id':identifier,'unit_id':identifier,'actor':actor,'timestamp':dates[identifier],
            'parent':None,'subtype':'implementation','strict_files':sorted(paths),'exploratory_files':sorted(paths),'scope_status':'git_history','proof':{'commit':identifier}})
    unattributed=defaultdict(set)
    for d in diagnostics:
        if d['reason']=='unattributed_commit':unattributed[d['commit']].add(d['path'])
    for identifier,paths in unattributed.items():
        events.append({'channel':'main_commits','event_id':identifier,'unit_id':identifier,'actor':None,'timestamp':dates[identifier],
            'parent':None,'subtype':'unattributed_implementation','strict_files':sorted(paths),'exploratory_files':sorted(paths),
            'scope_status':'unresolved_event_actor','proof':{'commit':identifier}})
    originals={p['number']:p for p in rich['prs']};frozen={p['id']:p for p in raw['prs']};by_number={p['number']:p for p in raw['prs']}
    supplemental=recovery.get('recovered_pr_commits',{})
    scopes={};scope_status={}
    proposal_path=OUTPUT/'proposal_recovery'/(spec['name']+'.json')
    proposals=read(proposal_path) if proposal_path.is_file() else {'prs':{},'api_sources':{}}
    if proposal_path.is_file() and proposals['source_identity']!=digest(sources):raise ValueError('Proposal recovery inputs changed')
    for number,p in by_number.items():
        original=originals.get(number,p)
        # Old exports use underlying issue IDs, recovery uses PR database IDs.
        # Repository + PR number are the exact canonical PR key. Issue creation
        # and PR creation clocks can differ, so those clocks are not equated.
        # retain the separate source IDs rather than equating their namespaces.
        if original.get('number')!=p['number']:raise ValueError('Supplemental PR number differs')
        chosen=p if p.get('commits') else original
        recovered=proposals['prs'].get(str(number));unavailable_constituents=False
        if recovered and recovered['complete']:
            recovered_commits=[]
            for c in recovered['commits']:
                if date(c['authoredDate'])>cutoff or date(c['committedDate'])>cutoff:continue
                changes=history['events'].get(c['oid'])
                if changes is None:unavailable_constituents=True;continue
                recovered_commits.append({'commit_hash':c['oid'],'author_date':c['authoredDate'],'committer_date':c['committedDate'],
                    'changes':[{'file':change['path']} for change in changes if change['status']!='D']})
            chosen={**p,'commits':recovered_commits}
        if not chosen.get('commits') and str(number) in supplemental:
            # REST list payload lacks file changes; resolve only commits already in the original export.
            chosen={**p,'commits':supplemental[str(number)]}
        paths,valid=proposal_scope(chosen,cutoff)
        scopes[p['id']]=sorted(paths & file_set)
        scope_status[p['id']]='observed_parent_scope' if chosen.get('commits') and valid and not unavailable_constituents else 'missing_historical_pr_constituent_scope'
    sideprs={p['id']:p for p in evidence.side['prs']}
    closure_path=OUTPUT/'closure_recovery'/(spec['name']+'.json')
    closure=read(closure_path) if closure_path.is_file() else {'merges':[],'api_sources':{}}
    if closure_path.is_file() and closure['source_identity']!=digest(sources):raise ValueError('Closure recovery inputs changed')
    closure_proofs={};commits_by_id={c['commit_hash']:c for c in evidence.raw['commits']}
    for proof in closure['merges']:
        if date(proof['merged_at'])>cutoff or proof['commit'] not in reachable:continue
        commit=commits_by_id.get(proof['commit'])
        if not commit or date(commit['committer_date'])>date(proof['merged_at']):continue
        parents=history.get('merge_parents',{}).get(proof['commit'],[])
        if not parents:continue
        changes=history['merge_events'].get(proof['commit'])
        if changes is None:continue
        paths=sorted({change['path'] for change in changes if change['status']!='D'}&file_set)
        closure_proofs[proof['pr_id']]={'files':paths,'merge_commit':proof['commit'],'first_parent':parents[0],'merged_at':proof['merged_at']}
    review_metadata={str(r['review_id']):r for p in side['prs'] for r in p['reviews']}
    comments=defaultdict(list)
    for c in recovery.get('inline_comments',[]):comments[str(c.get('pull_request_review_id'))].append(c)
    # Frozen original inline proofs can establish a subset even if new collection failed.
    issue_links=dated_issue_links(side['prs'],spec['repository'],cutoff)
    for e in evidence.events:
        c=e['kind'];actor=e['actor']
        if c not in CHANNELS or c=='main_commits':continue
        if actor is not None and evidence.identities.actors[actor].get('is_bot') is True:continue
        p=frozen.get(int(e['id'])) if c in ('prs_opened','prs_closed') else by_number.get(int(e['parent'])) if c=='reviews' else frozen.get(int(e['parent'])) if c=='pr_comments' else None
        parent=str(p['id']) if p else str(e.get('parent') or e['id'])
        exploratory=scopes.get(p['id'],[]) if p else sorted(set().union(*(set(scopes.get(i,[])) for i in issue_links.get(parent,set()))))
        strict=[];proof={};subtype=c;status='structurally_unverified_role_or_discussion'
        if c=='prs_closed':
            subtype='merged' if sideprs.get(p['id'],{}).get('merged') else 'closed_unmerged'
            if subtype=='merged' and p['id'] in closure_proofs:
                proof=closure_proofs[p['id']];strict=proof['files'];status='verified_merge_integration_patch'
        if c=='reviews':
            r=review_metadata[str(e['id'])];subtype=r.get('state','UNKNOWN')
            detail={'id':int(e['id']),'submitted_at':r['submitted_at'],'user':r.get('user') or {}}
            candidates=comments[str(e['id'])]
            paths,reason=verify_inline(detail,candidates,run['cutoff'])
            # Temporal identity was fitted once; do not refit it from recovered comments.
            strict=sorted({x['path'] for x in paths}&file_set)
            proof={'inline_proofs':paths,'shared_review_id':str(e['id'])}
            status='verified_inline_patch' if paths else 'historical_review_scope_unknown'
        if actor is None:status='unresolved_event_actor'
        strict_status=status
        exploratory_status=scope_status[p['id']] if p else 'dated_issue_pr_scope' if issue_links.get(parent) else 'no_dated_issue_pr_scope'
        if actor is None:exploratory_status='unresolved_event_actor'
        events.append({'channel':c,'event_id':e['id'],'unit_id':parent,'actor':actor,'timestamp':e['timestamp'],
            'parent':parent,'subtype':subtype,'strict_files':strict,'exploratory_files':exploratory,
            'scope_status':strict_status,'strict_scope_status':strict_status,'exploratory_scope_status':exploratory_status,
            'proof':proof,'retrospective_exposure':bool(exploratory),
            'exploratory_scope_complete':bool(p and scope_status[p['id']]=='observed_parent_scope' or c=='issue_comments' and issue_links.get(parent) and all(scope_status.get(i)=='observed_parent_scope' for i in issue_links[parent]))})
    events=deduplicate(events);availability={p:{} for p in ('strict','exploratory')}
    for policy in availability:
        for channel in CHANNELS:
            rows=[e for e in events if e['channel']==channel];reasons=Counter()
            for e in rows:
                if e['actor'] is None:reasons['unresolved_event_actor']+=1
                elif policy=='strict' and channel!='main_commits' and not e['strict_files']:
                    # A verified proof outside the eligible universe is an observed zero.
                    if not (channel=='reviews' and e['proof'].get('inline_proofs') or channel=='prs_closed' and e['proof'].get('merge_commit')):reasons[e['strict_scope_status']]+=1
                elif policy=='exploratory' and channel!='main_commits' and not e['exploratory_scope_complete']:reasons[e['exploratory_scope_status']]+=1
            complete=not reasons
            availability[policy][channel]={'complete':complete,'status':'complete' if complete else 'unknown_or_unsupported',
                'observed_events':len(rows),'scoped_events':sum(bool(e[policy+'_files']) for e in rows),
                'reason_counts':dict(reasons),'inline_collection_complete':recovery.get('inline_collection_complete') if channel=='reviews' else None}
    reference=resolve_reference(spec['reference_row'],evidence) if spec['cohort']=='historical' else {'eligible':False,'reason':'no_independent_reference','people':[]}
    anchor_path=ANCHOR/'comparisons'/spec['name']/(run['label']+'.json') if spec['cohort']=='historical' else None
    anchor=read(anchor_path) if anchor_path else None
    source_files={**sources,**native_sources,str(OUTPUT/'recovery'/(spec['name']+'.json')):sha(OUTPUT/'recovery'/(spec['name']+'.json'))}
    source_files.update(verify_inline_sources(spec,recovery))
    if closure_path.is_file():source_files.update({str(closure_path):sha(closure_path),**closure['api_sources']})
    if proposal_path.is_file():source_files.update({str(proposal_path):sha(proposal_path),**proposals['api_sources']})
    if anchor_path:source_files[str(anchor_path)]=sha(anchor_path)
    return {'name':spec['name'],'repository':spec['repository'],'cohort':spec['cohort'],'run':run,'actors':evidence.identities.actors,
        'files':files,'events':events,'availability':availability,'reference':reference,
        'numeric_label':spec.get('reference_row',{}).get('numeric_label'),'elicitation':spec.get('reference_row',{}).get('elicitation','unlabeled'),
        'truck_factor':baseline,'original_anchor':{'selection':anchor['selections']['knowledge'],'metrics':anchor['metrics']['knowledge']} if anchor else None,
        'implementation_diagnostics':diagnostics,'sources':source_files,
        'history_sha256':digest(history),'preparation_identity':preparation_identity(spec,sources),
        'limitations':['Strict scope is not independently validated expertise','Generic discussion and administrative roles may remain structurally unsupported']}


def prepare_one(spec,force=False):
    raw,side,rich,sources=raw_inputs(spec)
    paths=[OUTPUT/'evidence'/spec['name']/(run['label']+'.json') for run in spec['runs']]
    identity=preparation_identity(spec,sources)
    if not force and all(p.is_file() and read(p).get('preparation_identity')==identity for p in paths):
        saved_sources={k:v for p in paths for k,v in read(p)['sources'].items()}
        if all(sha(k)==v for k,v in saved_sources.items()):
            print(spec['name'],'prepared evidence cache verified',flush=True)
            return [str(p.relative_to(OUTPUT)) for p in paths]
    path=OUTPUT/'recovery'/(spec['name']+'.json')
    recovery=read(path) if path.is_file() else recover_one(spec,False)
    if recovery['source_identity']!=digest(sources) and recovery['sources']!={**sources,**{p:h for p,h in recovery['sources'].items() if str(ANCHOR/'reviews') in p}}:raise ValueError('Recovery source identity differs')
    history=load_history(spec);paths=[]
    for run in spec['runs']:
        case=build_case(spec,run,raw,side,rich,recovery,sources,history)
        dest=OUTPUT/'evidence'/spec['name']/(run['label']+'.json');save(dest,case);paths.append(str(dest.relative_to(OUTPUT)))
    print(spec['name'],'prepared',len(paths),'snapshots',flush=True)
    return paths


def prepare(workers=3,force=False):
    inventory();rows=[]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs={pool.submit(prepare_one,s,force):s for s in specifications() if s['status']=='complete'}
        for f in as_completed(jobs):
            s=jobs[f]
            try:rows.append({'name':s['name'],'cohort':s['cohort'],'status':'prepared','paths':f.result()})
            except Exception as e:
                print(s['name'],'BLOCKED',str(e)[:500],flush=True);rows.append({'name':s['name'],'cohort':s['cohort'],'status':'blocked','reason':str(e)[:1000]})
    for s in specifications():
        if s['status']!='complete':rows.append({'name':s['name'],'cohort':s['cohort'],'status':'blocked','reason':s.get('reason') or 'Original collection blocked'})
    save(OUTPUT/'preparation.json',sorted(rows,key=lambda r:r['name']))
    return rows


# Study runs and exports

def evaluated(data):
    result=evaluate(data)
    for policy in POLICIES:
        if data['original_anchor']:
            anchor=data['original_anchor'];metric=dict(anchor['metrics']);selection=anchor['selection']
            result['configurations'][policy+'/original_coverage']={'enabled_channels':['main_commits','reviews'],
                'eligible':metric['method_eligible'],'unavailable':{},'selection':selection,'metrics':metric,
                'qualified_owner_pairs':sum(len(ids) for ids in selection['qualified_owners'].values()),
                'provenance':'unchanged frozen original evidence and prediction'}
        baseline=data['truck_factor']
        if data['cohort']=='historical':
            metric=selection_metrics(baseline,data['reference'],data['numeric_label']);metric.update(method_eligible=True,numeric_eligible=True)
            result['configurations'][policy+'/truck_factor']={'eligible':True,'metrics':metric,'selection':baseline,
                'qualified_owner_pairs':None,'enabled_channels':[],'unavailable':{}}
    return {k:data[k] for k in ('name','repository','cohort','run','elicitation')}|result

def run_one(path):
    code=sources();evidence_hash=sha(path);protocol_hash=sha(OUTPUT/'protocol.json')
    destination=OUTPUT/'comparisons'/path.parent.name/path.name
    if destination.is_file():
        cached=read(destination)
        if cached.get('code')==code and cached.get('evidence_sha256')==evidence_hash and cached.get('protocol_sha256')==protocol_hash:
            expected=cached.get('result_identity');payload={k:v for k,v in cached.items() if k!='result_identity'}
            if expected!=digest(payload):raise ValueError('Cached RQ2 result was changed; refusing reuse')
            return cached
    data=read(path);result=evaluated(data)
    result.update(evidence_sha256=evidence_hash,protocol_sha256=protocol_hash,code=code)
    result['result_identity']=digest(result)
    save(destination,result)
    return result

def run(workers=3):
    freeze();population=read(OUTPUT/'preparation.json')
    paths=[OUTPUT/p for r in population if r['status']=='prepared' for p in r['paths']]
    records=[]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs={pool.submit(run_one,p):p for p in paths}
        for f in as_completed(jobs):
            r=f.result();records.append(r);print(r['name'],r['run']['label'],'all policies/configurations scored',flush=True)
    records.sort(key=lambda r:(r['name'],r['run']['label']));tables(records)
    save(OUTPUT/'execution.json',{'code':sources(),'runs':[r['name']+'/'+r['run']['label'] for r in records],
        'protocol_sha256':sha(OUTPUT/'protocol.json'),'repositories':len({r['name'] for r in records}),
        'method_runs':sum(len(r['configurations']) for r in records),'model_calls':0})
    return records

def summarize(cases,keys):
    if len({r['name'] for r in cases})!=len(cases):raise ValueError('Repository dates cannot be pooled as independent cases')
    numeric=[r for r in cases if all(r['configurations'][k]['metrics']['numeric_eligible'] for k in keys)]
    developer=[r for r in cases if all(r['configurations'][k]['metrics']['method_eligible'] and r['configurations'][k]['metrics']['developer_eligible'] for k in keys)]
    result={'numeric_n':len(numeric),'developer_n':len(developer),'numeric_repositories':[r['name'] for r in numeric],
        'developer_repositories':[r['name'] for r in developer],'scores':{}}
    for k in keys:
        result['scores'][k]={out:average([r['configurations'][k]['metrics'][field] for r in developer]) for out,field in (
            ('f1','f1'),('precision','precision'),('recall','recall'),('exact_set_rate','exact_set'))}
        result['scores'][k].update(count_mae=average([r['configurations'][k]['metrics']['numeric_absolute_error'] for r in numeric]),
            exact_count_rate=average([r['configurations'][k]['metrics']['numeric_exact'] for r in numeric]))
    if len(keys)==2:
        a,b=keys;deltas=[r['configurations'][a]['metrics']['f1']-r['configurations'][b]['metrics']['f1'] for r in developer]
        bounds=[]
        for r in cases:
            x,y=(r['configurations'][k]['metrics'] for k in keys)
            if x['method_eligible'] and y['method_eligible'] and f1_interval(x) is not None and f1_interval(y) is not None:
                lo,hi=f1_interval(x);blo,bhi=f1_interval(y);bounds.append((lo-bhi,hi-blo))
        result.update(f1_delta=average(deltas),bootstrap_95ci=interval(deltas),
            wins=sum(d>1e-12 for d in deltas),ties=sum(abs(d)<=1e-12 for d in deltas),losses=sum(d < -1e-12 for d in deltas),
            precision_delta=average([r['configurations'][a]['metrics']['precision']-r['configurations'][b]['metrics']['precision'] for r in developer]),
            recall_delta=average([r['configurations'][a]['metrics']['recall']-r['configurations'][b]['metrics']['recall'] for r in developer]),
            count_mae_increase_without=average([r['configurations'][b]['metrics']['numeric_absolute_error']-r['configurations'][a]['metrics']['numeric_absolute_error'] for r in numeric]),
            bounded_n=len(bounds),identity_delta_bounds=[average([x[0] for x in bounds]),average([x[1] for x in bounds])])
    return result

def summaries(records):
    result=[];historical=[r for r in records if r['cohort']=='historical']
    for label in sorted({r['run']['label'] for r in historical}):
        for stratum in ('all','baseline_prompted','independent'):
            cases=[r for r in historical if r['run']['label']==label and (stratum=='all' or r['elicitation']==stratum)]
            for policy in POLICIES:
                base={'policy':policy,'date':label,'elicitation':stratum}
                primary=[policy+'/full',*[policy+'/only_'+c for c in CHANNELS],*[policy+'/without_'+c for c in CHANNELS]]
                result.append(base|{'contrast':'all_variant_common','keys':primary}|summarize(cases,primary))
                for config in [*CONFIGS,'maximal_estimable_subset','original_coverage','truck_factor']:
                    key=policy+'/'+config
                    if not cases or key not in cases[0]['configurations']:continue
                    result.append(base|{'contrast':'standalone','variant':config,'keys':[key]}|summarize(cases,[key]))
                    if config!='full':result.append(base|{'contrast':'full_vs_variant','variant':config,'keys':[policy+'/full',key]}|summarize(cases,[policy+'/full',key]))
                for channel,config in ADDITIONS.items():
                    keys=[policy+'/'+config,policy+'/only_main_commits']
                    result.append(base|{'contrast':'commit_base_vs_added','variant':config,'channel':channel,'keys':keys}|summarize(cases,keys))
    return result

def exports(records, *, evidence_dir=None):
    evidence_dir = OUTPUT/'evidence' if evidence_dir is None else evidence_dir
    accuracy=[];predictions=[];availability=[];overlap=[]
    for r in records:
        data=read(evidence_dir/r['name']/(r['run']['label']+'.json'))
        base={k:r[k] for k in ('name','cohort','elicitation')}|{'date':r['run']['label'],'snapshot':r['run']['snapshot']}
        for policy in POLICIES:
            for c,status in data['availability'][policy].items():
                qualifications=r['qualifications'][policy]['qualified'][c]
                other={x for o in CHANNELS if o!=c for p,ids in r['qualifications'][policy]['qualified'][o].items() for x in [(p,a) for a in ids]}
                pairs={(p,a) for p,ids in qualifications.items() for a in ids}
                availability.append(base|{'policy':policy,'channel':c}|status|{'qualified_owner_pairs':len(pairs),
                    'unique_owner_pairs':len(pairs-other),'raw_events':sum(e['channel']==c for e in data['events'])})
            full=r['configurations'][policy+'/full']
            for key,v in r['configurations'].items():
                if not key.startswith(policy+'/'):continue
                variant=key.split('/',1)[1]
                if r['cohort']=='historical':accuracy.append(base|{'policy':policy,'variant':variant}|v['metrics'])
                if variant in ('full','truck_factor','original_coverage'):continue
                delta=change(full,v)
                predictions.append(base|{'policy':policy,'variant':variant,'eligible':full['eligible'] and v['eligible'],
                    'full_eligible':full['eligible'],'variant_eligible':v['eligible'],'diagnostic_only':not (full['eligible'] and v['eligible'])}|delta)
            commit_base=r['configurations'][policy+'/only_main_commits']
            for channel,config in ADDITIONS.items():
                v=r['configurations'][policy+'/'+config]
                predictions.append(base|{'policy':policy,'variant':'add_'+channel,'reference_variant':'only_main_commits',
                    'eligible':commit_base['eligible'] and v['eligible'],'full_eligible':commit_base['eligible'],
                    'variant_eligible':v['eligible'],'diagnostic_only':not (commit_base['eligible'] and v['eligible'])}|change(commit_base,v))
        overlap.extend(base|x for x in r['overlap'])
    return {'per_repository_accuracy.csv':accuracy,'prediction_changes.csv':predictions,'signal_availability.csv':availability,'signal_overlap.csv':overlap}

def prediction_summary(rows, *, cohort="collected_30"):
    result=[]
    for policy in POLICIES:
        for variant in [k for k in CONFIGS if k!='full']+['maximal_estimable_subset']+['add_'+c for c in ADDITIONS]:
            allrows=[r for r in rows if r['cohort']==cohort and r['policy']==policy and r['variant']==variant]
            eligible=[r for r in allrows if r['eligible']];resolved=[r for r in eligible if r['resolved_identity_sets']]
            result.append({'policy':policy,'variant':variant,'eligible_n':len(eligible),'resolved_n':len(resolved),
                'eligible_repositories':[r['name'] for r in eligible],'changed_n':sum(r['changed'] for r in eligible),
                'changed_rate':average([r['changed'] for r in eligible]),'mean_jaccard':average([r['jaccard'] for r in resolved]),
                'mean_factor_delta':average([r['factor_delta'] for r in eligible]),
                'mean_absolute_factor_delta':average([abs(r['factor_delta']) for r in eligible]),
                'mean_owner_pairs_delta':average([r['owner_pairs_delta'] for r in eligible]),
                'diagnostic_only_n':sum(r['diagnostic_only'] for r in allrows),
                'partial_prediction_changed_n':sum(r['changed'] for r in allrows if r['diagnostic_only'])})
    return result

def tables(records, output=None):
    output = OUTPUT if output is None else output
    return write_tables(output, summaries(records), exports(records, evidence_dir=output/'evidence'))

def write_tables(output, summary, data, *, prediction_cohort="collected_30"):
    pred=prediction_summary(data['prediction_changes.csv'], cohort=prediction_cohort)
    save(output/'accuracy_summary.json',summary);save(output/'prediction_summary.json',pred)
    for name,rows in data.items():csv_file(output/name,rows)
    csv_file(output/'prediction_summary.csv',pred)
    flat=[]
    for s in summary:
        for method,score in s['scores'].items():flat.append({k:v for k,v in s.items() if k!='scores'}|{'method':method}|score)
    csv_file(output/'accuracy_summary.csv',flat)
    save(output/'summary.json',{'accuracy':summary,'predictions':pred})
    return summary,pred


# Reporting

def table(headers,rows):
    return '\n'.join(['| '+' | '.join(headers)+' |','|'+'---|'*len(headers),*['| '+' | '.join(str(v) for v in r)+' |' for r in rows]])

def fmt(value):return 'not estimable' if value is None else f'{value:.3f}'

def report(out=OUTPUT):
    os.environ.setdefault('MPLCONFIGDIR', '/tmp/repoatlas-rq2-mpl')
    import matplotlib

    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import numpy as np

    out=Path(out);summary=read(out/'summary.json');accuracy=summary['accuracy'];pred=summary['predictions']
    preparation=read(out/'preparation.json');inventory=read(out/'inventory.json')
    availability=list(csv.DictReader((out/'signal_availability.csv').open()))
    representative=[r for r in availability if r['date'] in ('month_midpoint','catalog_cutoff')]
    changes=list(csv.DictReader((out/'prediction_changes.csv').open()))
    overlaps=list(csv.DictReader((out/'signal_overlap.csv').open()))
    figures=out/'figures';figures.mkdir(exist_ok=True)
    def savefig(name):
        plt.tight_layout()
        for ext in ('png','pdf'):plt.savefig(figures/(name+'.'+ext),dpi=150,bbox_inches='tight')
        plt.close()
    def get(policy,variant,contrast='full_vs_variant',date='month_midpoint',elicitation='all'):
        return next((r for r in accuracy if r['policy']==policy and r['date']==date and r['elicitation']==elicitation and r['contrast']==contrast and r.get('variant')==variant),None)
    def short(name):return name.removeprefix('eval-20261201-')
    names=sorted({r['name'] for r in representative})
    fig,axes=plt.subplots(1,2,figsize=(12,max(6,len(names)*.19)),sharey=True)
    for ax,policy in zip(axes,POLICIES):
        arr=np.full((len(names),6),np.nan)
        for i,n in enumerate(names):
            for j,c in enumerate(CHANNELS):
                row=next((r for r in representative if r['name']==n and r['policy']==policy and r['channel']==c),None)
                if row:arr[i,j]=1 if row['complete']=='True' else .5 if int(row['scoped_events'])>0 else 0
        ax.imshow(arr,vmin=0,vmax=1,cmap='RdYlGn',aspect='auto');ax.set_title(policy.title()+' evidence availability')
        ax.set_xticks(range(6),[LABELS[c] for c in CHANNELS],rotation=60,ha='right')
        ax.set_yticks(range(len(names)),[short(n) for n in names],fontsize=7)
    fig.suptitle('Green: complete · yellow: partial scoped evidence · red: unavailable',fontsize=10)
    savefig('availability')
    fig,axes=plt.subplots(1,2,figsize=(12,4.5))
    for ax,policy in zip(axes,POLICIES):
        rows=[get(policy,'without_'+c) for c in CHANNELS];vals=[r['f1_delta'] if r else None for r in rows]
        for i,(r,v) in enumerate(zip(rows,vals)):
            if v is None:ax.text(i,0,'N/A',ha='center',va='bottom',fontsize=8)
            else:ax.bar(i,v,color='#267eb3' if v>=0 else '#c44b45');ax.annotate(f"n={r['developer_n']}",(i,v),ha='center',xytext=(0,5),textcoords='offset points',fontsize=8)
        ax.axhline(0,color='gray',lw=.8);ax.set_xticks(range(6),[LABELS[c] for c in CHANNELS],rotation=35,ha='right')
        ax.set_xlim(-.6,5.6)
        ax.set_title(policy.title()+': full F1 − ablated F1');ax.set_ylabel('Positive = signal helps reference F1')
        if all(v is None for v in vals):ax.set_ylim(-.05,.15);ax.text(2.5,.09,'No complete paired developer cohort',ha='center',fontsize=9)
    savefig('accuracy_contribution')
    fig,axes=plt.subplots(1,2,figsize=(12,4.5))
    for ax,policy in zip(axes,POLICIES):
        for i,c in enumerate(CHANNELS):
            r=get(policy,'only_'+c,'standalone');v=r['scores'][policy+'/only_'+c]['f1'] if r else None
            if v is None:ax.text(i,.02,'N/A',ha='center',fontsize=8)
            else:ax.bar(i,v,color='#267eb3');ax.text(i,v+.02,f"n={r['developer_n']}",ha='center',fontsize=8)
        ax.set_ylim(0,1.1);ax.set_xticks(range(6),[LABELS[c] for c in CHANNELS],rotation=35,ha='right')
        ax.set_title(policy.title()+': signal alone');ax.set_ylabel('Macro developer F1')
    fig.suptitle('Availability cohorts differ: bars do not establish a fair signal ranking',fontsize=10)
    savefig('signal_alone')
    names30=sorted(r['name'] for r in inventory if r['cohort']=='collected_30')
    fig,axes=plt.subplots(1,2,figsize=(12,9),sharey=True)
    for ax,policy in zip(axes,POLICIES):
        arr=np.full((30,6),np.nan)
        for i,n in enumerate(names30):
            for j,c in enumerate(CHANNELS):
                r=next((r for r in changes if r['name']==n and r['policy']==policy and r['variant']=='without_'+c),None)
                if r and r['eligible']=='True' and r['resolved_identity_sets']=='True':arr[i,j]=1-float(r['jaccard'])
        cmap=plt.get_cmap('YlOrRd').copy();cmap.set_bad('#dddddd')
        im=ax.imshow(np.ma.masked_invalid(arr),vmin=0,vmax=1,cmap=cmap,aspect='auto')
        ax.set_xticks(range(6),[LABELS[c] for c in CHANNELS],rotation=40,ha='right');ax.set_yticks(range(30),[short(n) for n in names30],fontsize=8)
        ax.set_title(policy.title()+': developer-set change')
    # Manual spacing avoids tight_layout and colorbar incompatibility.
    fig.subplots_adjust(left=.28,bottom=.15,right=.84,wspace=.25)
    fig.colorbar(im,cax=fig.add_axes([.87,.23,.018,.60]),label='1 − Jaccard; gray = unavailable')
    for ext in ('png','pdf'):fig.savefig(figures/('prediction_changes.'+ext),dpi=150,bbox_inches='tight')
    plt.close(fig)
    fig,axes=plt.subplots(1,2,figsize=(12,9),sharey=True)
    for ax,policy in zip(axes,POLICIES):
        arr=np.full((30,6),np.nan)
        for i,n in enumerate(names30):
            for j,c in enumerate(CHANNELS):
                r=next((r for r in changes if r['name']==n and r['policy']==policy and r['variant']=='without_'+c),None)
                if r:arr[i,j]=1-float(r['actor_jaccard'])
        cmap=plt.get_cmap('YlOrRd').copy();cmap.set_bad('#ddd')
        im=ax.imshow(np.ma.masked_invalid(arr),vmin=0,vmax=1,cmap=cmap,aspect='auto')
        ax.set_xticks(range(6),[LABELS[c] for c in CHANNELS],rotation=40,ha='right');ax.set_yticks(range(30),[short(n) for n in names30],fontsize=8)
        ax.set_title(policy.title()+': observed-evidence diagnostics')
    fig.subplots_adjust(left=.28,bottom=.15,right=.84,wspace=.25)
    fig.colorbar(im,cax=fig.add_axes([.87,.23,.018,.60]),label='1 − actor-ID Jaccard; includes partial evidence')
    for ext in ('png','pdf'):fig.savefig(figures/('observed_prediction_changes.'+ext),dpi=150,bbox_inches='tight')
    plt.close(fig)
    fig,axes=plt.subplots(1,2,figsize=(11,4.5))
    for ax,policy in zip(axes,POLICIES):
        arr=np.full((6,6),np.nan)
        for i,a in enumerate(CHANNELS):
            for j,b in enumerate(CHANNELS):
                rows=[r for r in overlaps if r['date']=='catalog_cutoff' and r['policy']==policy and {r['first'],r['second']}=={a,b}]
                union=sum(int(r['union_pairs']) for r in rows);shared=sum(int(r['shared_pairs']) for r in rows)
                if union:arr[i,j]=shared/union
        cmap=plt.get_cmap('Blues').copy();cmap.set_bad('#ddd');ax.imshow(np.ma.masked_invalid(arr),vmin=0,vmax=1,cmap=cmap)
        ax.set_xticks(range(6),[LABELS[c] for c in CHANNELS],rotation=45,ha='right');ax.set_yticks(range(6),[LABELS[c] for c in CHANNELS]);ax.set_title(policy.title()+': qualified ownership overlap')
        for i in range(6):
            for j in range(6):
                if not np.isnan(arr[i,j]):ax.text(j,i,f'{arr[i,j]:.2f}',ha='center',va='center',fontsize=8)
    savefig('signal_overlap')
    strict_full=get('strict','full','standalone')
    review_add=get('strict','commits_plus_reviews','commit_base_vs_added')
    answers=['## Findings at a glance','',
        f"The strict full six-channel model has developer n={strict_full['developer_n']} and count n={strict_full['numeric_n']}. "+
        ('**A complete six-signal accuracy ranking is not estimable.** This is a file-scope/evidence limitation, not six measured zero effects.' if not strict_full['developer_n'] else 'Use its paired ablations below to assess added reference accuracy.'),'',
        f"Adding verified reviews to commits changes historical macro F1 by **{fmt(review_add['f1_delta'])}** on the same **{review_add['developer_n']} repositories**. Sparse historical review evidence limits what this says about review-rich projects.",'',
        'On the additional 30 repositories, the following secondary exploratory comparisons add one signal to a commits-only base. Counts describe changes in observed actor-ID sets on complete paired cases; they do not establish improved accuracy.','',
        table(['Added signal','Eligible pairs','Changed actor sets'],[[LABELS[c],r['eligible_n'],r['changed_n']] for c in ADDITIONS
            for r in pred if r['policy']=='exploratory' and r['variant']=='add_'+c]),'',
        'Signal-alone scores, partial-evidence diagnostics, qualified ownership overlap and the exact excluded cases follow below. Do not compare different cohort averages as a single importance ranking.','']
    lines=['# RQ2: Which signals matter for RepoAtlas Coverage?','',
        '**Exploratory deterministic signal ablation. No LLM judge, weight tuning, or new reference labels.**','',
        'This six-channel extension studies commits, PR opening, PR closure, submitted reviews, PR discussion comments and issue comments separately. The original two-channel Coverage result remains an unchanged anchor. The production activity weights identify the channels; this method combines file qualifications through OR rather than summing activity weights.','',
        f"Accounted for {len(inventory)} repositories: 34 historical labeled-catalog entries and 30 separately collected entries. Prepared {sum(r['status']=='prepared' for r in preparation)} repositories; blocked {sum(r['status']!='prepared' for r in preparation)}. Every exclusion is retained in preparation.json.",'',*answers,
        '## How to interpret importance','',
        'Accuracy contribution is F1(full) − F1(full without a signal), computed on the same eligible repositories. Positive values support added reference accuracy; negative values are retained. Signal-alone F1 describes independent performance and is not the same as additional value. Different eligibility populations cannot establish a signal ranking.','',
        'On the additional 30 repositories, prediction change measures sensitivity rather than correctness. A larger set change or factor change does not mean a better method.','',
        'Strict primary evidence requires defensible event-time file scope. Exploratory parent scope allows retrospective pre-cutoff PR exposure and dated issue links; it is not evidence that the actor knew every associated file. PR administrative roles remain proxies even when their scope is verified. Unknown scope, collection failure, observed zero activity and below-threshold evidence remain distinct.','',
        '## Figure 1: evidence availability','',
        '![Evidence availability](figures/availability.png)','',
        'Complete means every enabled surviving event has usable attribution/scope under that policy, including verified zero-event channels. Partial scope can support diagnostic traces but does not authorize full-model point accuracy. Structural absence of knowledge proof is different from a failed API request. Recovery cannot manufacture expertise evidence from administrative actions.','',
        '## Figure 2: paired accuracy contribution','',
        '![Accuracy contributions](figures/accuracy_contribution.png)','']
    for policy in POLICIES:
        rows=[]
        for c in CHANNELS:
            r=get(policy,'without_'+c)
            if not r:continue
            rows.append([LABELS[c],r['developer_n'],fmt(r['f1_delta']),r['numeric_n'],fmt(r['count_mae_increase_without']),str(r['bootstrap_95ci'])])
        lines += [f'### {policy.title()} representative-date paired results','',table(['Signal removed','Developer n','F1 contribution','Count n','MAE increase after removal','F1 bootstrap interval'],rows),'']
        if all(get(policy,'without_'+c)['developer_n']==0 for c in CHANNELS):
            lines += ['**The full-model developer contribution ranking is not estimable under this policy.** N/A bars are not zero effects. Inspect standalone and maximal-estimable-subset diagnostics; do not substitute exploratory results for unavailable strict findings.','']
    lines += ['## Figure 3: signal-alone diagnostics','', '![Signal alone](figures/signal_alone.png)','',
        'These bars print their individual cohort sizes. Empty-event channels can legitimately qualify nobody and score zero; missing file-scope proof instead produces unavailable results. The common all-variant cohort and paired repository lists are retained in accuracy_summary.json.','']
    for policy in POLICIES:
        rows=[]
        for c in CHANNELS:
            r=get(policy,'only_'+c,'standalone');score=r['scores'][policy+'/only_'+c]
            rows.append([LABELS[c],r['developer_n'],fmt(score['precision']),fmt(score['recall']),fmt(score['f1']),fmt(score['exact_set_rate']),r['numeric_n'],fmt(score['count_mae'])])
        lines += [f'### {policy.title()} signal-alone scores','',table(['Signal','Developer n','Precision','Recall','F1','Exact-set rate','Count n','Count MAE'],rows),'']
    lines += ['### Secondary paired additions to a commits-only base','',
        'These fixed secondary diagnostics test one additional channel at a time where its scope and implementation evidence are usable. They were fixed before the full accuracy run to handle the anticipated empty all-six cohort. They do not replace the primary full-model ranking. Positive F1 differences favor the added signal, and cohort sizes can differ by channel.','']
    for policy in POLICIES:
        rows=[]
        for c,config in ADDITIONS.items():
            r=get(policy,config,'commit_base_vs_added')
            rows.append([LABELS[c],r['developer_n'],fmt(r['f1_delta']),r['numeric_n'],fmt(r['count_mae_increase_without']),str(r['bootstrap_95ci'])])
        lines += [policy.title()+':','',table(['Added signal','Developer n','F1 change vs commits','Count n','MAE reduction vs commits','F1 bootstrap interval'],rows),'']
    lines += ['## Figure 4: prediction changes on the other 30 repositories','', '![Prediction changes](figures/prediction_changes.png)','',
        'Each cell compares the full model with one signal removed. Zero means identical resolved developer sets; larger values mean greater change. Gray cells lack a complete paired prediction or resolved identities. Partial-evidence changes remain in prediction_changes.csv with diagnostic_only=true and are never averaged into the complete-case results.','']
    for policy in POLICIES:
        rows=[]
        for c in CHANNELS:
            r=next(r for r in pred if r['policy']==policy and r['variant']=='without_'+c)
            rows.append([LABELS[c],r['eligible_n'],r['changed_n'],r['resolved_n'],fmt(r['mean_jaccard']),fmt(r['mean_absolute_factor_delta']),r['diagnostic_only_n']])
        lines += [f'### {policy.title()} prediction sensitivity','',table(['Signal removed','Eligible n','Changed sets','Resolved n','Mean Jaccard','Mean absolute factor change','Partial-only cases'],rows),'']
    lines += ['### Observed-evidence diagnostics for all prepared collected repositories','',
        '![Observed-evidence diagnostics](figures/observed_prediction_changes.png)','',
        'This additional matrix retains predictions from the evidence actually observed, including partial and structurally unsupported channels. It compares actor identity units rather than claiming all aliases are resolved people. It describes how the implementation behaves on known evidence; it is not a complete-case signal ranking, an accuracy estimate, or a substitute for the gray primary cells above. Unknown knowledge could change these traces.','']
    for policy in POLICIES:
        rows=[]
        for c in CHANNELS:
            r=next(r for r in pred if r['policy']==policy and r['variant']=='without_'+c)
            rows.append([LABELS[c],r['diagnostic_only_n'],r['partial_prediction_changed_n']])
        lines += [f'{policy.title()} partial-evidence cases:','',table(['Signal removed','Partial cases','Changed observed actor sets'],rows),'']
    lines += ['### Secondary prediction changes after adding one signal to commits','',
        'These complete paired cases can remain estimable when the six-channel model is unavailable. A changed prediction still does not establish improved accuracy on the unlabeled 30.','']
    for policy in POLICIES:
        rows=[]
        for c in ADDITIONS:
            r=next(r for r in pred if r['policy']==policy and r['variant']=='add_'+c)
            rows.append([LABELS[c],r['eligible_n'],r['changed_n'],r['resolved_n'],fmt(r['mean_jaccard']),fmt(r['mean_absolute_factor_delta'])])
        lines += [policy.title()+':','',table(['Added signal','Eligible n','Changed sets','Resolved n','Mean Jaccard','Mean absolute factor change'],rows),'']
    lines += ['## Figure 5: overlapping evidence','', '![Signal overlap](figures/signal_overlap.png)','',
        'The matrix aggregates shared qualified developer/file pairs over the collected 30. Empty unions and the diagonal are gray. High overlap can explain why a signal has little leave-one-out effect despite working alone. This measures overlap, not independent evidence of accuracy. Submitted reviews may use inline comments as their scope proof; those comments are not counted again as PR discussion.','',
        '## Anchors, subtypes and limitations','',
        'Accuracy exports retain the original Coverage anchor and the unchanged native Truck-Factor comparator. The audit independently replays the anchor from its original evidence. Native factor count is scored separately from resolved-person set accuracy. Review-state and closure-subtype diagnostics, and the commits-plus-PR-opening contrast, are separately tagged; a merge is not counted as a seventh weighted signal. Review states are observed collection-time values, not a complete reconstruction of later dismissals.','',
        'Historical snapshots are reconstructions, not verified original evaluation SHAs. Labels were already known when the Coverage approach was designed, and the developer-label cohort is baseline-prompted; independent reference strata are reported separately. The additional 30 have no independent critical-developer references. Repeated snapshot dates are sensitivity analyses rather than independent observations.','',
        'A signal can have no measured benefit because its evidence is sparse or overlaps other channels. Administrative PR actions and generic discussion may be structurally unsuitable for strict file knowledge. Fixed two-unit/0.5 thresholds are experimental knowledge proxies. Greedy removals are not guaranteed minimum removal sets, and coverage curves do not validate real maintenance deterioration.','',
        'GraphQL recovery records and their API responses are pinned by hashes and checked against Git. The audit rebuilds file evidence from those retained recovery inputs; it does not independently rederive every GraphQL normalization step. Inline recovery records are independently reconciled with their retained API pages and original review proofs.','',
        '## Reproduce and inspect','',
        '```sh\nrtk proxy .venv/bin/python -m evaluation.rq2 inventory\nrtk proxy .venv/bin/python -m evaluation.rq2 recover --network\nrtk proxy .venv/bin/python -m evaluation.rq2 recover-scopes --network\nrtk proxy .venv/bin/python -m evaluation.rq2 recover-proposals --network\nrtk proxy .venv/bin/python -m evaluation.rq2 prepare\nrtk proxy .venv/bin/python -m evaluation.rq2 run\nrtk proxy .venv/bin/python -m evaluation.rq2 report\nrtk proxy .venv/bin/python -m evaluation.rq2 audit\n```','',
        'The seal command creates a new integrity contract once after review and never replaces an existing contract. Ordinary audits are offline, verify pinned original inputs and source, replay evidence and all scores, and regenerate report text, CSV/JSON and PNG figures. PDFs are hash-verified because creation metadata can vary.','',
        'Data: protocol.json, inventory.json, preparation.json, recovery_status.json, signal_availability.csv, signal_overlap.csv, per_repository_accuracy.csv, accuracy_summary.json/csv, prediction_changes.csv and prediction_summary.json/csv. Evidence and comparison records retain exact source hashes, actor IDs, file qualifications and removal traces.']
    (out/'report.md').write_text('\n'.join(lines)+'\n')
    artifacts=[out/'report.md',*figures.glob('*'),*out.glob('*.csv'),out/'accuracy_summary.json',out/'prediction_summary.json',out/'summary.json']
    save(out/'report_artifacts.json',{str(p.relative_to(out)):sha(p) for p in artifacts})
    # No audit/scope member: a package cannot contain its own checksum contract.
    with zipfile.ZipFile(out/'report_package.zip','w',zipfile.ZIP_DEFLATED) as z:
        for p in sorted(set(artifacts+[out/'report_artifacts.json',out/'protocol.json',out/'inventory.json',out/'preparation.json',out/'recovery_status.json',out/'analysis_plan.json',out/'execution.json'])):
            z.write(p,str(p.relative_to(out)))
    return out/'report.md'


# Full integrity audit

def verify_files(files):
    for name,expected in files.items():
        p=ROOT/name
        if '..' in Path(name).parts or not p.resolve().is_relative_to(ROOT.resolve()):raise ValueError('Audit path escapes workspace')
        if not p.is_file():raise ValueError('Required file missing: '+name)
        if sha(p)!=expected:raise ValueError('Required file changed: '+name)

def original_unchanged():
    previous=read(OUTPUT/'original_comparison_hashes.json')
    verify_files(previous['files'])
    path=ROOT/'results/evaluation/knowledge_coverage_v1/audit_scope.json'
    if sha(path)!=previous['scope_sha256']:raise ValueError('Original audit scope changed')
    return len(previous['files'])

def seal():
    path=OUTPUT/'audit_scope.json'
    if path.exists() or path.with_suffix('.sha256').exists():raise ValueError('RQ2 scope already sealed; refusing to refresh expectations')
    original_unchanged();execution=read(OUTPUT/'execution.json')
    if execution['code']!=sources():raise ValueError('Run source changed before sealing; rerun the new study')
    files=dict(read(OUTPUT/'original_comparison_hashes.json')['files'])
    for name,h in sources().items():files[name]=h
    for p in Path(__file__).parent.glob('*.py'):
        if not p.name.startswith('test_'):files[str(p.relative_to(ROOT))]=sha(p)
    for p in OUTPUT.rglob('*'):
        if p.is_file() and p.name not in ('audit.json','audit_scope.json','audit_scope.sha256') and not p.name.endswith('.tmp'):
            files[str(p.relative_to(ROOT))]=sha(p)
    for p in (OUTPUT/'evidence').glob('*/*.json'):
        for name,h in read(p)['sources'].items():
            source=Path(name)
            if not source.resolve().is_relative_to(ROOT):raise ValueError('Source outside workspace')
            if sha(source)!=h:raise ValueError('Input changed before sealing')
            files[str(source.relative_to(ROOT))]=h
    from evaluation.bus_factor.audit import environment
    contract={'version':1,'files':dict(sorted(files.items())),'runs':execution['runs'],'code':sources(),
        'environment':environment(),'protocol_sha256':sha(OUTPUT/'protocol.json'),
        'policy':'offline evidence, Git, model, paired metric, export and figure replay; no archive dependencies'}
    save(path,contract);path.with_suffix('.sha256').write_text(sha(path)+'\n')
    print('RQ2 scope sealed:',len(files),'files;',len(execution['runs']),'snapshot runs',flush=True)

def load_contract(directory=None):
    directory = OUTPUT if directory is None else directory
    path=directory/'audit_scope.json'
    if not path.is_file() or not path.with_suffix('.sha256').is_file():raise ValueError('Restore the missing RQ2 audit scope; audit never creates it')
    if sha(path)!=path.with_suffix('.sha256').read_text().strip():raise ValueError('RQ2 audit scope checksum differs')
    return read(path)

def audit():
    contract=load_contract();verify_files(contract['files']);old_n=original_unchanged()
    from evaluation.bus_factor.audit import environment
    if contract['environment']!=environment():raise ValueError('Audit environment changed')
    if contract['code']!=sources():raise ValueError('RQ2 source population changed')
    if contract['protocol_sha256']!=sha(OUTPUT/'protocol.json'):raise ValueError('Frozen RQ2 protocol differs')
    prepared=read(OUTPUT/'preparation.json');declared={p for r in prepared if r['status']=='prepared' for p in r['paths']}
    actual={'evidence/'+str(p.relative_to(OUTPUT/'evidence')) for p in (OUTPUT/'evidence').glob('*/*.json')}
    if declared!=actual:raise ValueError('Missing or extra evidence run')
    expected=set(contract['runs']);actual={p.parent.name+'/'+p.stem for p in (OUTPUT/'comparisons').glob('*/*.json')}
    if len(contract['runs'])!=len(expected) or actual!=expected:raise ValueError('Missing, extra or duplicate comparison run')
    if len(prepared)!=64 or {r['name'] for r in prepared}!={s['name'] for s in specifications()}:raise ValueError('Repository accounting differs')
    records=[];replayed=0
    for spec in specifications():
        entry=next(r for r in prepared if r['name']==spec['name'])
        if entry['status']!='prepared':
            if not entry.get('reason'):raise ValueError('Blocked repository lacks a reason')
            continue
        raw,side,rich,input_sources=raw_inputs(spec)
        recovery=read(OUTPUT/'recovery'/(spec['name']+'.json'))
        history=load_history(spec)
        for run in spec['runs']:
            data=build_case(spec,run,raw,side,rich,recovery,input_sources,history)
            path=OUTPUT/'evidence'/spec['name']/(run['label']+'.json')
            if data!=read(path):raise ValueError('Rebuilt evidence differs: '+spec['name']+'/'+run['label'])
            saved=read(OUTPUT/'comparisons'/spec['name']/(run['label']+'.json'));replay=evaluated(data)
            if any(saved[k]!=v for k,v in replay.items()):raise ValueError('Replayed configuration differs')
            if saved['evidence_sha256']!=sha(path) or saved['code']!=contract['code']:raise ValueError('Execution identity changed')
            if saved.get('result_identity')!=digest({k:v for k,v in saved.items() if k!='result_identity'}):raise ValueError('Result identity differs')
            if data['original_anchor']:
                from evaluation.bus_factor.knowledge import evaluate as original_evaluate
                original=original_evaluate(read(ANCHOR/'evidence'/spec['name']/(run['label']+'.json')))
                if original['selections']['knowledge']!=data['original_anchor']['selection'] or original['metrics']['knowledge']!=data['original_anchor']['metrics']:
                    raise ValueError('Original Coverage anchor replay differs')
            records.append(saved);replayed+=len(saved['configurations'])
        print(spec['name'],'RQ2 evidence/configurations replayed',flush=True)
    records.sort(key=lambda r:(r['name'],r['run']['label']))
    # Table export helpers read evidence using the study OUTPUT; copy links first.
    with tempfile.TemporaryDirectory(prefix='repoatlas-rq2-audit-') as tmp:
        temp=Path(tmp);(temp/'evidence').symlink_to(OUTPUT/'evidence',target_is_directory=True)
        tables(records, output=temp)
        for name in ('accuracy_summary.json','prediction_summary.json','summary.json','per_repository_accuracy.csv',
            'prediction_changes.csv','signal_availability.csv','signal_overlap.csv','prediction_summary.csv','accuracy_summary.csv'):
            if (temp/name).read_bytes()!=(OUTPUT/name).read_bytes():raise ValueError('Regenerated export differs: '+name)
        for name in ('preparation.json','inventory.json','recovery_status.json','protocol.json','analysis_plan.json','execution.json'):
            shutil.copyfile(OUTPUT/name,temp/name)
        report(temp)
        if (temp/'report.md').read_bytes()!=(OUTPUT/'report.md').read_bytes():raise ValueError('Regenerated report differs')
        for p in (OUTPUT/'figures').glob('*.png'):
            if sha(temp/'figures'/p.name)!=sha(p):raise ValueError('Regenerated PNG differs')
    with zipfile.ZipFile(OUTPUT/'report_package.zip') as package:
        if package.testzip():raise ValueError('Report package CRC failure')
        for n in package.namelist():
            if package.read(n)!=(OUTPUT/n).read_bytes():raise ValueError('Package member differs: '+n)
    result={'status':'passed','required_files':len(contract['files']),'repositories_accounted_for':64,
        'repositories_prepared':sum(r['status']=='prepared' for r in prepared),'snapshot_runs':len(records),
        'configuration_replays':replayed,'raw_and_git_evidence_rebuilt':True,'tables_and_report_replayed':True,
        'original_comparison_files_unchanged':old_n,'scope_sha256':sha(OUTPUT/'audit_scope.json'),'model_calls':0,'network_calls':0}
    save(OUTPUT/'audit.json',result);print(result,flush=True);return result


# Dashboard weight ablation

BENCHMARK = ROOT / "results/evaluation/reference_comparison"
DASHBOARD_OUTPUT = ROOT / "results/evaluation/rq2_signal_ablation"
SIGNALS = {
    "commit_weight": "Commits",
    "pr_weight_open": "PR openings",
    "pr_weight_close": "PR closures",
    "review_weight": "Submitted reviews",
    "comment_weight": "PR discussion comments",
    "issue_weight": "Issue comments",
}


def dashboard_score(counts, weights, record):
    native = bus_factor(weighted_entries(counts, weights), 0.5)
    selection = {
        "native_bus_factor": native["bus_factor"],
        "unresolved_units": [],
        "units": [{"actor_ids": [person["actor_id"]]} for person in native["developers"]],
    }
    return selection_metrics(selection, record["reference"], record["numeric_label"])


def dashboard_activity(benchmark, name, reachability, *, midpoint_only):
    recovery = benchmark / "recovery" / name
    bundle = read(recovery / "bundle.json")
    raw_path = recovery / Path(bundle["raw_path"]).name
    side_path = recovery / Path(bundle["side_path"]).name
    raw_hash = sha(raw_path)
    if (raw_hash, sha(side_path)) != tuple(
        bundle["files"][bundle[key]] for key in ("raw_path", "side_path")
    ):
        raise ValueError(f"Input checksum changed for {name}")
    raw, side = read(raw_path), read(side_path)
    coverage(raw, side, raw_hash)
    archived = read(reachability / f"{name}.json") if reachability is not None else None
    for run in bundle["runs"]:
        if midpoint_only and run["label"] != "month_midpoint":
            continue
        if archived is None:
            checkout = benchmark / "checkouts" / Path(bundle["checkout"]).name
            reachable = set(git(checkout, "rev-list", run["snapshot"]).decode().splitlines())
        else:
            reachable = set(archived[run["snapshot"]].splitlines())
            if run["snapshot"] not in reachable:
                raise ValueError(f"Invalid archived reachability for {name}/{run['label']}")
        yield run, reconstruct(raw, side, run["snapshot"], reachable, run["cutoff"]).counts()


def replay_dashboard(benchmark, *, reachability=None, check_snapshot=None,
                     midpoint_references=None):
    rows = []
    ledger = read(benchmark / "recovery_ledger.json")
    for name, entry in sorted(ledger.items()):
        if entry["status"] != "complete" or (
            midpoint_references is not None and name not in midpoint_references
        ):
            continue
        for run, counts in dashboard_activity(benchmark, name, reachability,
                                              midpoint_only=midpoint_references is not None):
            date = run["label"]
            record = read(benchmark / "comparisons" / name / f"{date}.json")
            if record["status"] != "complete" or record["run"] != run:
                raise ValueError(f"Benchmark snapshot differs for {name}/{date}")
            full = dashboard_score(counts, DEFAULT_WEIGHTS, record)
            if full != record["metrics"]["default"]:
                raise ValueError(f"Dashboard default replay_dashboard differs for {name}/{date}")
            if check_snapshot is not None:
                check_snapshot(record, counts)
            if midpoint_references is not None:
                record = {**record, "reference": midpoint_references[name]}
                full = dashboard_score(counts, DEFAULT_WEIGHTS, record)
            for weight, signal in SIGNALS.items():
                ablated = dashboard_score(counts, {**DEFAULT_WEIGHTS, weight: 0.0}, record)
                rows.append({
                    "repository": name, "date": date, "snapshot": run["snapshot"],
                    "elicitation": record["elicitation"], "signal": signal,
                    "activity_events": sum(entry[ACTIVITY_FIELDS[weight]] for entry in counts),
                    "reference_count": record["numeric_label"],
                    "full_count": full["native_bus_factor"], "ablated_count": ablated["native_bus_factor"],
                    "full_absolute_error": full["numeric_absolute_error"],
                    "ablated_absolute_error": ablated["numeric_absolute_error"],
                    "full_f1": full.get("f1"), "ablated_f1": ablated.get("f1"),
                    "full_identity_exclusion": full.get("developer_reason"),
                    "ablated_identity_exclusion": ablated.get("developer_reason"),
                    "actor_set_changed": full["selected_actor_ids"] != ablated["selected_actor_ids"],
                })
                if midpoint_references is not None:
                    rows[-1].update(
                        full_unresolved_aliases=full["unresolved_email_identities"],
                        ablated_unresolved_aliases=ablated["unresolved_email_identities"],
                    )
    return rows


def summarize_dashboard(rows):
    summary = []
    for date in sorted({row["date"] for row in rows}):
        dated = [row for row in rows if row["date"] == date]
        # A common cohort lets every signal use the same resolved developer-set baseline.
        unresolved = {row["repository"] for row in dated
                      if row["full_f1"] is None or row["ablated_f1"] is None}
        for signal in SIGNALS.values():
            numeric = [row for row in dated if row["signal"] == signal]
            developer = [row for row in numeric if row["repository"] not in unresolved]
            f1_deltas = [row["full_f1"] - row["ablated_f1"] for row in developer]
            mae_deltas = [row["ablated_absolute_error"] - row["full_absolute_error"]
                          for row in numeric]
            summary.append({
                "date": date, "signal": signal,
                "developer_n": len(developer), "numeric_n": len(numeric),
                "developer_with_activity": sum(row["activity_events"] > 0 for row in developer),
                "numeric_with_activity": sum(row["activity_events"] > 0 for row in numeric),
                "numeric_activity_events": sum(row["activity_events"] for row in numeric),
                "developer_repositories": [row["repository"] for row in developer],
                "full_macro_f1": mean([row["full_f1"] for row in developer]),
                "ablated_macro_f1": mean([row["ablated_f1"] for row in developer]),
                "f1_contribution": mean(f1_deltas), "f1_bootstrap_95ci": interval(f1_deltas),
                "full_count_mae": mean([row["full_absolute_error"] for row in numeric]),
                "ablated_count_mae": mean([row["ablated_absolute_error"] for row in numeric]),
                "count_mae_contribution": mean(mae_deltas),
                "count_mae_bootstrap_95ci": interval(mae_deltas),
                "actor_sets_changed": sum(row["actor_set_changed"] for row in numeric),
                "counts_changed": sum(row["full_count"] != row["ablated_count"] for row in numeric),
            })
    return summary


def dashboard_main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", type=Path, default=BENCHMARK)
    parser.add_argument("--output", type=Path, default=DASHBOARD_OUTPUT)
    args = parser.parse_args(argv)
    rows = replay_dashboard(args.benchmark)
    summary = summarize_dashboard(rows)
    write_csv(args.output / "dashboard" / "dashboard_per_repository.csv", rows, rows[0])
    write_csv(args.output / "dashboard" / "dashboard_summary.csv", summary, summary[0])
    print(f"Verified and scored {len(rows) // len(SIGNALS)} repository snapshots")


# Published file-level replay

FILE_LEVEL_TABLES = (
    "accuracy_summary.csv", "accuracy_summary.json", "per_repository_accuracy.csv",
    "prediction_changes.csv", "prediction_summary.csv", "prediction_summary.json",
    "signal_availability.csv", "signal_overlap.csv", "summary.json",
)
REPORT_INPUTS = (
    "analysis_plan.json", "execution.json", "inventory.json",
    "preparation.json", "protocol.json", "recovery_status.json",
)


def replay_file_level(inputs, output):
    """Rebuild published file-level results from the bundle's prepared evidence."""
    relative = Path("rq2_signal_ablation/coverage")
    archive, destination = inputs / relative, output / relative
    scope = load_contract(archive)
    published_root = OUTPUT.relative_to(ROOT)

    def verify_hash(name, actual):
        expected = scope["files"].get((published_root / name).as_posix())
        if actual != expected:
            raise ValueError(f"File-level RQ2 checksum differs: {name}")

    expected = {name + ".json" for name in scope["runs"]}
    if not expected or len(expected) != len(scope["runs"]):
        raise ValueError("Invalid file-level RQ2 snapshot population")
    evidence_dir = archive / "evidence"
    comparisons_dir = archive / "comparisons"
    for folder in (evidence_dir, comparisons_dir):
        actual = {p.relative_to(folder).as_posix() for p in folder.rglob("*.json")}
        if actual != expected:
            raise ValueError(f"File-level RQ2 snapshot population differs in {folder.name}")

    records = []
    exported = {}
    for name in sorted(expected):
        evidence_path = evidence_dir / name
        comparison_path = comparisons_dir / name
        evidence_hash = sha(evidence_path)
        verify_hash(f"evidence/{name}", evidence_hash)
        verify_hash(f"comparisons/{name}", sha(comparison_path))
        saved = read(comparison_path)
        replayed = evaluated(read(evidence_path))
        payload = replayed | {
            "evidence_sha256": evidence_hash,
            "protocol_sha256": scope["protocol_sha256"],
            "code": scope["code"],
        }
        if (payload | {"result_identity": digest(payload)}) != saved:
            raise ValueError(f"File-level RQ2 result differs: {name}")

        for filename, rows in exports([replayed], evidence_dir=evidence_dir).items():
            exported.setdefault(filename, []).extend(rows)
        # Keep only the fields used by summaries, not each case's file ownership traces.
        records.append({
            **{key: replayed[key] for key in ("name", "cohort", "run", "elicitation")},
            "configurations": {
                key: {"metrics": result["metrics"]} for key, result in replayed["configurations"].items()
            },
        })

    destination.mkdir(parents=True)
    write_tables(destination, summaries(records), exported)
    for name in FILE_LEVEL_TABLES:
        verify_hash(name, sha(archive / name))
        verify_hash(name, sha(destination / name))

    package_path = archive / "report_package.zip"
    verify_hash("report_package.zip", sha(package_path))
    with zipfile.ZipFile(package_path) as package:
        for name in package.namelist():
            verify_hash(name, hashlib.sha256(package.read(name)).hexdigest())
        for name in REPORT_INPUTS:
            (destination / name).write_bytes(package.read(name))
        if sha(destination / "protocol.json") != scope["protocol_sha256"]:
            raise ValueError("File-level RQ2 protocol checksum differs")
        verify_hash("report.md", sha(report(destination)))
        expected_figures = {name for name in package.namelist() if name.startswith("figures/")}
    actual_figures = {p.relative_to(destination).as_posix() for p in (destination / "figures").iterdir()}
    if actual_figures != expected_figures:
        raise ValueError("File-level RQ2 report figure set differs")
    print(f"Verified {len(expected)} file-level RQ2 snapshots and {len(FILE_LEVEL_TABLES)} tables; rebuilt the report and figures.",
          flush=True)


# Command line

def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == 'dashboard':
        return dashboard_main(argv[1:])
    p=argparse.ArgumentParser(description=__doc__, epilog='Use dashboard to run the dashboard ablation.')
    p.add_argument('command',choices=('inventory','recover','recover-scopes','recover-proposals','prepare','run','report','seal','audit','all'))
    p.add_argument('--workers',type=int,choices=range(1,5),default=3)
    p.add_argument('--network',action='store_true',help='Allow targeted GitHub evidence recovery')
    p.add_argument('--repository',help='Retry recovery for one dataset name')
    p.add_argument('--force',action='store_true',help='Rebuild prepared evidence after all recovery stages finish')
    a=p.parse_args(argv);freeze()
    if a.command=='inventory':
        rows=inventory();print('Catalogued',len(rows),'repositories');return
    if a.command=='recover-scopes' or a.command=='all' and a.network:
        if not a.network:p.error('recover-scopes requires --network')
        recover_closures(a.workers)
    if a.command=='recover-proposals' or a.command=='all' and a.network:
        if not a.network:p.error('recover-proposals requires --network')
        recover_proposals(a.workers)
    if a.command in ('recover','all'):
        from dotenv import load_dotenv
        load_dotenv(ROOT/'.env')
        recover(a.network,a.workers,a.repository)
    if a.command in ('prepare','all'):
        prepare(a.workers,a.force)
    if a.command in ('run','all'):
        run(a.workers)
    if a.command in ('report','all'):
        print(report())
    if a.command=='seal':
        seal()
    if a.command=='audit':
        audit()


if __name__ == "__main__":
    entrypoint = __spec__.name if __spec__ else ""
    if entrypoint.endswith(".dashboard.__main__"):
        dashboard_main()
    else:
        main()
