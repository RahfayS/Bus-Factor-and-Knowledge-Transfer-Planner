"""RepoAtlas Coverage rules, evidence, scoring, and reporting."""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import datetime, timezone
from fractions import Fraction
import json
import math
from pathlib import Path
import random
import re
from statistics import mean
import tempfile
import time

from api.server import DEFAULT_WEIGHTS, bus_factor, weighted_entries
from data_preprocessing.project_evidence import commit_profile, timestamp
from evaluation.bus_factor.reference import (
    command, coverage, f1_interval, fingerprint, git, java_executable,
    reconstruct, selection_metrics, write_csv,
)
from evaluation.reference_sources import API, ROOT, digest, read, save, sha


# Artifact locations

ARTIFACT_FOLDERS = {
    "tables": {
        "eligibility.csv", "matched_size.csv", "per_repository.csv",
        "reference_manifest.csv", "review_ablation.csv",
        "repoAtlas_v_truckFactor_summary.csv", "summary.json",
    },
    "replay": {
        "eligibility.json", "implementation.json", "method_labels.json",
        "preservation.json", "protocol.json", "reference_manifest.json",
    },
    "audit": {"audit.json", "audit_scope.json", "audit_scope.sha256", "report_artifacts.json", "report_package.zip"},
}


def artifact_path(root, name):
    name = Path(name)
    if name == Path("tables/repoAtlas_v_truckFactor.csv"):
        return root / name.name
    if len(name.parts) == 1:
        for folder, names in ARTIFACT_FOLDERS.items():
            if name.name in names:
                return root / folder / name
    return root / name


# Coverage qualification and removal

CONFIGURATIONS = {
    'knowledge': {'relative': .5, 'review_minimum': 2, 'reviews': True, 'universe': 'native'},
    'implementation_only': {'relative': .5, 'review_minimum': 2, 'reviews': False, 'universe': 'native'},
    'relative_025': {'relative': .25, 'review_minimum': 2, 'reviews': True, 'universe': 'native'},
    'relative_075': {'relative': .75, 'review_minimum': 2, 'reviews': True, 'universe': 'native'},
    'reviews_1': {'relative': .5, 'review_minimum': 1, 'reviews': True, 'universe': 'native'},
    'reviews_3': {'relative': .5, 'review_minimum': 3, 'reviews': True, 'universe': 'native'},
    'all_files': {'relative': .5, 'review_minimum': 2, 'reviews': True, 'universe': 'all'},
}


def qualify(files, implementation, reviews, actors, *, relative=.5, review_minimum=2, use_reviews=True):
    """Freeze OR-qualified owners. IDs in each channel are deduplicated events."""
    if not 0 < relative <= 1 or review_minimum < 1:
        raise ValueError('Invalid qualification configuration')
    result = {}
    for path in sorted(set(files)):
        channels = []
        for mapping in (implementation, reviews if use_reviews else {}):
            channels.append({a: sorted(set(ids)) for a, ids in mapping.get(path, {}).items()
                             if a in actors and actors[a].get('is_bot') is not True and ids})
        impl, rev = channels
        maxima = [max((len(ids) for ids in c.values()), default=0) for c in channels]
        all_commits = set().union(*(set(ids) for ids in impl.values())) if impl else set()
        singleton = len(all_commits) == 1 and len(impl) == 1
        evidence = {}
        for actor in sorted(set(impl) | set(rev)):
            ni, nr = len(impl.get(actor, [])), len(rev.get(actor, []))
            si = math.log1p(ni)/math.log1p(maxima[0]) if maxima[0] else 0.
            sr = math.log1p(nr)/math.log1p(maxima[1]) if maxima[1] else 0.
            qi = (ni >= 2 or singleton and ni == 1) and si >= relative
            qr = nr >= review_minimum and sr >= relative
            evidence[actor] = {'implementation_ids': impl.get(actor, []), 'review_pr_ids': rev.get(actor, []),
                               'implementation_strength': si, 'review_strength': sr,
                               'implementation_qualified': qi, 'review_qualified': qr}
        result[path] = {'owners': sorted(a for a, e in evidence.items()
                                         if e['implementation_qualified'] or e['review_qualified']),
                        'evidence': evidence, 'singleton_history': singleton}
    return result


def remove(qualified, *, rank_to=0):
    """Greedy estimate; fixed owners and denominator, exact rational tie scores.

Continue the ranking beyond the stopping set only when a matched-size diagnostic
needs it. The bus factor and selected set always use the original stopping point.
"""
    if not qualified:
        raise ValueError('Empty eligible file universe')
    owners = {p: set(v['owners']) for p, v in qualified.items()}
    actor_files = defaultdict(set)
    for p, ids in owners.items():
        for a in ids:
            actor_files[a].add(p)
    denominator = len(owners)
    initial = covered = sum(bool(v) for v in owners.values())
    selected, ranking, steps = [], [], []
    stopped = 2*covered < denominator
    while actor_files and (not stopped or len(ranking) < rank_to):
        scores = {}
        for a, paths in actor_files.items():
            lost = sum(len(owners[p]) == 1 for p in paths)
            credit = sum((Fraction(1, len(owners[p])) for p in paths), Fraction(0))
            scores[a] = (lost, credit, len(paths))
        actor = min(scores, key=lambda a: (-scores[a][0], -scores[a][1], -scores[a][2], a))
        lost = sorted(p for p in actor_files[actor] if len(owners[p]) == 1)
        for p in actor_files.pop(actor):
            owners[p].remove(actor)
        covered -= len(lost)
        ranking.append(actor)
        if not stopped:
            selected.append(actor)
        steps.append({'actor_id': actor, 'newly_uncovered_files': lost,
                      'remaining_covered_files': covered, 'remaining_coverage': covered/denominator,
                      'marginal_loss': scores[actor][0],
                      'fractional_credit': str(scores[actor][1]), 'qualified_files': scores[actor][2],
                      'in_stopping_set': not stopped,
                      'tied_on_marginal_loss': sum(v[0] == scores[actor][0] for v in scores.values())})
        if 2*covered < denominator:
            stopped = True
    if not stopped:
        raise ValueError('Removal exhausted without crossing threshold')
    return {'native_bus_factor': len(selected),
            'units': [{'unit_id': a, 'actor_ids': [a]} for a in selected], 'unresolved_units': [],
            'ranking': ranking, 'steps': steps, 'eligible_files': denominator,
            'initial_covered_files': initial, 'initial_coverage': initial/denominator,
            'initial_gap_files': sorted(p for p, v in qualified.items() if not v['owners']),
            'review_only_owner_pairs': sum(e['review_qualified'] and not e['implementation_qualified']
                                          for v in qualified.values() for e in v.get('evidence', {}).values()),
            'qualified_owners': {p: v['owners'] for p, v in qualified.items()}}


# Frozen protocol and source fingerprints

RESULTS = ROOT/'results/evaluation'
OUTPUT = RESULTS/'knowledge_coverage'
SOURCE = RESULTS/'reference_comparison'
TOOL = ROOT/'Truck-Factor/gittruckfactor'
SETTINGS = {
    'version': 'knowledge-coverage-v1', 'configurations': CONFIGURATIONS,
    'primary': 'knowledge', 'comparators': ['truck_factor', 'default'],
    'current_repoatlas_weights': DEFAULT_WEIGHTS, 'current_repoatlas_threshold': .5,
    'implementation_minimum': 2, 'singleton': 'exactly one eligible human commit for entire file',
    'strength': 'log1p(distinct events)/max human log1p(distinct events), per channel/file',
    'qualification': 'implementation OR review; fixed before removal; known bots excluded',
    'review_proof': 'dated review with pinned historical patch proof or file-specific inline diff proof',
    'unknown_review_scope': 'exclude full-model point estimates; retain implementation-only',
    'paths': 'exact snapshot paths; no heuristic rename credit; deleted files excluded',
    'commits': 'nonmerge, reachable pinned SHA, author and committer time <= cutoff',
    'denominator': 'fixed native baseline eligible-file manifest; all regular tracked files sensitivity',
    'stop': 'remaining covered files < 0.5 * eligible files; initial gaps included; valid initial zero retained',
    'removal': 'max immediate uncovered files; max sum reciprocal remaining owners; max owned files; stable ID',
    'ranking_k': 'resolved person count of native TF selection; never reference count',
    'date_labels': ['month_start','month_midpoint','month_end','legacy_cutoff'],
    'representative_date': 'month_midpoint', 'seed': 3060, 'bootstrap_resamples': 2000,
    'metric': 'repository macro developer F1; native count MAE separately',
    'claims': 'exploratory; no inferential hypothesis tests or significance claims',
    'cohorts': 'three-method intersection first; pairwise and provenance strata separately',
    'model_calls': 0,
}


def result_path(path):
    """Resolve paths embedded in the saved evaluation before the folders were renamed."""
    path = Path(path)
    absolute = ROOT/path
    for current in (OUTPUT, SOURCE):
        previous = current.with_name(current.name + '_v1')
        if absolute.is_relative_to(previous):
            suffix = absolute.relative_to(previous)
            if '..' not in suffix.parts:
                return artifact_path(current, suffix) if current == OUTPUT else current/suffix
    if absolute.is_relative_to(OUTPUT):
        return artifact_path(OUTPUT, absolute.relative_to(OUTPUT))
    return path


def protected_files():
    paths = set()
    for folder in ('api', 'data_preprocessing', 'evaluation', 'tests', 'coverage'):
        paths.update(p for p in (ROOT/folder).rglob('*') if p.is_file()
                     and p.suffix in ('.py','.json','.java','.md')
                     and not p.name.startswith(('knowledge_', 'knowledge.py', 'test_knowledge', 'KnowledgeManifest')))
    for folder in ('comparisons','figures','recovery','repository_identities','sources'):
        paths.update(p for p in (SOURCE/folder).rglob('*') if p.is_file())
    paths.update(p for p in SOURCE.glob('*') if p.is_file())
    paths.add(ROOT/'dataset/truck_factors.json')
    return {str(p): sha(p) for p in sorted(paths)}


def freeze(output=OUTPUT):
    output = Path(output).resolve()
    if output != OUTPUT:
        raise ValueError('Use the isolated knowledge_coverage directory')
    output.mkdir(parents=True,exist_ok=True)
    expected = {'settings': SETTINGS, 'reference_manifest_sha256': sha(SOURCE/'reference_manifest.json'),
                'source_protocol_sha256': sha(SOURCE/'protocol.json'), 'tool': fingerprint(TOOL)}
    expected = read_normalized(expected)
    path = artifact_path(output, 'protocol.json')
    if path.exists():
        actual = read(path)
        if {k:actual[k] for k in expected} != expected:
            raise ValueError('Frozen rules/inputs changed; use a new experiment version')
    else:
        preservation = artifact_path(output, 'preservation.json')
        save(preservation, {'files': protected_files()})
        save(path,{**expected,'frozen_at':datetime.now(timezone.utc).isoformat(),
                   'preservation_sha256':sha(preservation)})
    return read(path)


def read_normalized(value):
    import json
    return json.loads(json.dumps(value))


# Historical evidence collection

def unquote(path):
    if path.startswith('"'):
        return ast.literal_eval('b'+path).decode('utf-8')
    return path


def parse_raw_log(data):
    """Consume Git raw NUL fields; filename contents never act as delimiters."""
    fields, result, current, i = data.split(b'\0'), {}, None, 0
    while i < len(fields):
        token = fields[i].lstrip(b'\n'); i += 1
        if not token:
            continue
        if token == b'COMMIT':
            current = fields[i].decode('ascii'); i += 1
            if not re.fullmatch('[a-f0-9]{40}', current):
                raise ValueError('Invalid raw Git commit')
            result[current] = []
        elif token.startswith(b':'):
            if current is None or i >= len(fields):
                raise ValueError('Malformed raw Git record')
            status = token.split()[-1].decode('ascii')
            path = fields[i].decode('utf-8'); i += 1
            result[current].append({'status':status, 'path':path})
        else:
            raise ValueError('Unexpected raw Git field: '+repr(token[:60]))
    return result


def histories(name, bundle):
    checkout = result_path(bundle['checkout'])
    tip = max(bundle['runs'],key=lambda r:r['cutoff'])['snapshot']
    path = OUTPUT/'histories'/(name+'.json')
    identity = digest([tip,sha(Path(__file__)),bundle['files']])
    if path.exists() and read(path).get('identity') == identity:
        return read(path)
    data = git(checkout,'log','--no-merges','--root','--raw','--no-abbrev','--no-renames',
               '-z','--format=COMMIT%x00%H%x00',tip,'--')
    events = parse_raw_log(data)
    result = {'identity':identity,'tip':tip,'events':events,'raw_log_sha256':digest(data.hex()),
              'source_files':bundle['files']}
    save(path,result)
    return result


def tracked(checkout, snapshot):
    result = {}
    for item in git(checkout,'ls-tree','-r','-z','--full-tree',snapshot).split(b'\0'):
        if item:
            header,path=item.split(b'\t',1)
            result[path.decode('utf-8')] = header.decode().split()[0]
    return result


def native_manifest(name, bundle, run, baseline):
    key = digest([run['snapshot'],name,sha(ROOT/'evaluation/bus_factor/KnowledgeManifest.java'),baseline['baseline_cache_key']])
    dest = OUTPUT/'native_manifests'/(key+'.json')
    if dest.exists():
        return read(dest)
    checkout = result_path(bundle['checkout'])
    with tempfile.TemporaryDirectory(prefix='repoatlas-knowledge-manifest-') as temporary:
        isolated=Path(temporary)/'checkout'; listing=Path(temporary)/'files.txt'
        command(['git','-c','core.hooksPath=/dev/null','clone','--quiet','--shared','--no-checkout',
                 '--',str(checkout.resolve()),str(isolated)])
        command(['git','-C',str(isolated),'-c','core.hooksPath=/dev/null','checkout','--quiet','--detach',run['snapshot']])
        command(['bash','-e','commit_log_script.sh',str(isolated)],cwd=TOOL/'scripts',timeout=900)
        execution=command([java_executable(),'-Dstdout.encoding=UTF-8','-Dstderr.encoding=UTF-8',
                           '-cp',str(TOOL/'target/gittruckfactor-1.0.jar')+':'+str(TOOL/'target/lib/*'),
                           str(ROOT/'evaluation/bus_factor/KnowledgeManifest.java'),str(isolated),
                           baseline.get('repository_alias',name.replace('-', '/',1)),str(listing)],cwd=TOOL,timeout=900)
        original_paths=listing.read_text().splitlines()
    files=sorted(unquote(p) for p in original_paths)
    if len(set(files))!=len(files):
        raise ValueError('Duplicate native manifest path')
    # Native logs expose percentages rounded to two decimal places. Check every
    # selected author's reported file count against the actual native denominator.
    cached=read(SOURCE/'baseline_cache'/baseline['baseline_cache_key']/'result.json')
    for d in cached['developers']:
        if abs(100*d['files']/len(files)-d['file_percentage']) > .00501:
            raise ValueError('Native manifest denominator differs from baseline percentages')
    tree=tracked(checkout,run['snapshot'])
    if not set(files)<=tree.keys():
        raise ValueError('Native paths are not snapshot-tracked files')
    result={'snapshot':run['snapshot'],'repository':bundle['repository'],'baseline_cache_key':baseline['baseline_cache_key'],
            'files':files,'file_count':len(files),'all_regular_files':sorted(p for p,m in tree.items() if m in ('100644','100755')),
            'tree_modes':tree,'native_count_reconciled':True,'sidecar_stdout':execution.stdout.strip(),
            'helper_sha256':sha(ROOT/'evaluation/bus_factor/KnowledgeManifest.java')}
    save(dest,result)
    return result


def implementation(evidence, history, files):
    result=defaultdict(lambda:defaultdict(set)); diagnostics=[]
    for c in evidence.raw['commits']:
        actor=evidence.identities.resolve(commit_profile(c))
        changes=history['events'].get(c['commit_hash'])
        if changes is None:  # Merge commits are deliberately not in this history.
            continue
        for change in changes:
            path=change['path']
            if path not in files or change['status']=='D':
                continue
            if actor is None:
                diagnostics.append({'commit':c['commit_hash'],'path':path,'reason':'unattributed_commit'})
            elif evidence.identities.actors[actor]['is_bot'] is not True:
                result[path][actor].add(c['commit_hash'])
    return {p:{a:sorted(v) for a,v in authors.items()} for p,authors in result.items()},diagnostics


def verify_inline(review, comments, cutoff):
    """File-specific inline patch proof, never final PR union exposure.

    Generic approvals without pinned historical patch scope remain unknown.
    An inline comment proves only its explicit file, not every PR file.
    """
    if not review.get('user',{}).get('id') or not timestamp(review.get('submitted_at')):
        return [],'missing_reviewer_or_submission'
    if timestamp(review['submitted_at'])>timestamp(cutoff):
        return [],'after_cutoff'
    paths=[]
    for c in comments:
        if c.get('pull_request_review_id')!=review['id']:
            raise ValueError('Comment review identity mismatch')
        if not c.get('path') or not c.get('diff_hunk') or not c.get('original_commit_id'):
            continue
        if (c.get('user') or {}).get('id')!=review['user']['id']:
            continue
        created=timestamp(c.get('created_at'))
        if created is None or created>timestamp(review['submitted_at']) or created>timestamp(cutoff):
            continue
        # The original inline hunk is the surviving immutable patch observation.
        # A later current position/commit is deliberately not used.
        paths.append({'path':c['path'],'comment_id':c['id'],
                      'original_commit':c['original_commit_id'],'created_at':c['created_at'],
                      'diff_hunk_sha256':digest(c['diff_hunk'])})
    return paths,None if paths else 'historical_review_patch_scope_unknown'


def recover_reviews():
    """REST review + inline evidence collection, cached and resumable."""
    from dotenv import load_dotenv
    load_dotenv(ROOT/'.env')
    freeze(); api=API(OUTPUT/'api_cache')
    ledger=read(SOURCE/'recovery_ledger.json')
    for name,bundle in ledger.items():
        if bundle['status']!='complete':
            continue
        dest=OUTPUT/'reviews'/(name+'.json')
        identity=digest([bundle['files'],sha(Path(__file__))])
        if dest.exists() and read(dest).get('identity')==identity and read(dest)['collection_status']=='complete':
            continue
        side=read(result_path(bundle['side_path'])); rows=[];errors=[]
        for pr in side['prs']:
            for old in pr['reviews']:
                try:
                    prefix='/repos/'+bundle['repository']+'/pulls/'+str(pr['number'])+'/reviews/'+str(old['review_id'])
                    detail=api.get(prefix)
                    if detail['id']!=old['review_id'] or detail.get('submitted_at')!=old['submitted_at'] or (detail.get('user') or {}).get('id')!=(old.get('user') or {}).get('id'):
                        raise ValueError('Recovered review conflicts with frozen event')
                    comments=api.pages(prefix+'/comments')
                    rows.append({'pr_number':pr['number'],'pr_id':pr['id'],'review':detail,'comments':comments})
                except ValueError as e:
                    errors.append({'review_id':old['review_id'],'reason':str(e)})
                # Successful GETs cache before this pause. No token is persisted.
                time.sleep(.2)
        result={'identity':identity,'repository':bundle['repository'],
                'collection_status':'incomplete' if errors else 'complete','rows':rows,'errors':errors,
                'source_files':bundle['files']}
        save(dest,result)
        print(name,'review evidence',len(rows),'errors',len(errors),flush=True)


def reviews_at(evidence, recovered, cutoff):
    records={str(row['review']['id']):row for row in recovered.get('rows',[])}
    evidence_ids={e['id']:e for e in evidence.events if e['kind']=='reviews'}
    result=defaultdict(lambda:defaultdict(set)); audit=[];unknown=[]
    for identifier,event in evidence_ids.items():
        row=records.get(identifier)
        if row is None:
            unknown.append({'review_id':identifier,'reason':'review_detail_unavailable'});continue
        paths,reason=verify_inline(row['review'],row['comments'],cutoff)
        actor=event['actor']
        if actor is None:
            unknown.append({'review_id':identifier,'reason':'reviewer_unresolved'});continue
        if evidence.identities.actors[actor]['is_bot'] is True:
            continue
        if reason:
            unknown.append({'review_id':identifier,'reason':reason});continue
        for proof in paths:
            result[proof['path']][actor].add(str(row['pr_id']))
            audit.append({'review_id':identifier,'actor_id':actor,'pr_id':row['pr_id'],**proof})
    return {'counts':{p:{a:sorted(ids) for a,ids in authors.items()} for p,authors in result.items()},
            'proofs':audit,'unknown':unknown,'eligible_review_events':len(evidence_ids),
            'complete':not unknown,
            'scope_rule':'file-specific inline patch proof; general approvals remain unknown'}


# Benchmark preparation, scoring, and verification

CODE = ("evaluation/bus_factor/knowledge.py", "evaluation/bus_factor/KnowledgeManifest.java")


def code_hashes():
    return {p:sha(ROOT/p) for p in CODE}


def prepare_one(row,bundle):
    name=row['name']; checkout=result_path(bundle['checkout'])
    for p,expected in bundle['files'].items():
        if sha(result_path(p))!=expected:raise ValueError('Source input changed: '+p)
    proof_path=SOURCE/'repository_identities'/(name+'.json')
    if read(proof_path)['canonical_repository']!=bundle['repository']:
        raise ValueError('Repository identity mismatch')
    raw_path,side_path=result_path(bundle['raw_path']),result_path(bundle['side_path'])
    raw,side=read(raw_path),read(side_path)
    coverage(raw,side,sha(raw_path))
    history=histories(name,bundle)
    review_path=OUTPUT/'reviews'/(name+'.json')
    recovered=read(review_path) if review_path.exists() else {}
    prepared=[]
    for run in bundle['runs']:
        original_path=SOURCE/'comparisons'/name/(run['label']+'.json')
        original=read(original_path)
        if original['status']!='complete' or original['run']!=run:
            raise ValueError('Comparator snapshot missing or differs')
        for p,expected in original['source_files'].items():
            if sha(result_path(p))!=expected:raise ValueError('Comparator input changed')
        reachable=set(git(checkout,'rev-list',run['snapshot']).decode().splitlines())
        evidence=reconstruct(raw,side,run['snapshot'],reachable,run['cutoff'])
        native=bus_factor(weighted_entries(evidence.counts(),DEFAULT_WEIGHTS),.5)
        if [p['actor_id'] for p in native['developers']] != [u['unit_id'] for u in original['selections']['default']['units']]:
            raise ValueError('Current production RepoAtlas replay differs')
        tf={**original['selections']['truck_factor'],'repository_alias':row['repository']}
        manifest=native_manifest(name,bundle,run,tf)
        allfiles=set(manifest['files'])|set(manifest['all_regular_files'])
        impl,diagnostics=implementation(evidence,history,allfiles)
        reviews=reviews_at(evidence,recovered,run['cutoff'])
        ranked=sorted(weighted_entries(evidence.counts(),DEFAULT_WEIGHTS),key=lambda e:(
            -e['contribution'],e.get('github_id') is None,e.get('github_id') or 0,e.get('email') or ''))
        record={'name':name,'repository':bundle['repository'],'run':run,'elicitation':row['elicitation'],
                'numeric_label':row['numeric_label'],'reference':original['reference'],
                'actors':evidence.identities.actors,'implementation':impl,'reviews':reviews,
                'manifest':manifest,'diagnostics':diagnostics,
                'comparators':{m:original['selections'][m] for m in ('default','truck_factor')},
                'current_ranking':[p['actor_id'] for p in ranked if p['contribution']>0],
                'source_files':{**original['source_files'],str(original_path):sha(original_path),
                    str(OUTPUT/'histories'/(name+'.json')):sha(OUTPUT/'histories'/(name+'.json')),
                    **({str(review_path):sha(review_path)} if review_path.exists() else {})}}
        dest=OUTPUT/'evidence'/name/(run['label']+'.json');save(dest,record)
        prepared.append(dest)
    return prepared


def prepare(workers=2):
    freeze();manifest=read(SOURCE/'reference_manifest.json');ledger=read(SOURCE/'recovery_ledger.json')
    eligibility=[];futures={}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for row in manifest['repositories']:
            bundle=ledger.get(row['name'],{})
            entry={'name':row['name'],'recovery_status':bundle.get('status','missing'),
                   'developer_reference_status':row['developer_status'],'snapshot_provenance':row['snapshot_provenance'],
                   'status':'blocked','reason':bundle.get('error'),'runs_prepared':0}
            eligibility.append(entry)
            if bundle.get('status')=='complete':futures[pool.submit(prepare_one,row,bundle)]=entry
        for future in as_completed(futures):
            entry=futures[future]
            try:
                paths=future.result();entry.update(status='prepared',reason=None,runs_prepared=len(paths))
                reviews=[read(p)['reviews'] for p in paths]
                entry.update(review_complete_runs=sum(r['complete'] for r in reviews),
                             unknown_review_scopes=sum(len(r['unknown']) for r in reviews))
            except Exception as error:
                entry['reason']=str(error)[:1800]
            print(entry['name'],entry['status'],entry.get('reason') or '',flush=True)
            save(artifact_path(OUTPUT,'eligibility.json'),eligibility)
    save(artifact_path(OUTPUT,'eligibility.json'),eligibility)
    write_csv(artifact_path(OUTPUT,'eligibility.csv'),eligibility,list(dict.fromkeys(k for e in eligibility for k in e)))
    return eligibility


def evaluate(data):
    metrics={m:selection_metrics(s,data['reference'],data['numeric_label']) for m,s in data['comparators'].items()}
    for v in metrics.values():v.update(method_eligible=True,numeric_eligible=True)
    selections=dict(data['comparators']);qualifications={}; matched={}
    tfmetric=metrics['truck_factor'];k=tfmetric['selected_person_count']
    for name,cfg in CONFIGURATIONS.items():
        files=data['manifest']['files' if cfg['universe']=='native' else 'all_regular_files']
        q=qualify(files,data['implementation'],data['reviews']['counts'],data['actors'],
                  relative=cfg['relative'],review_minimum=cfg['review_minimum'],use_reviews=cfg['reviews'])
        s=remove(q,rank_to=k or 0)
        metric=selection_metrics(s,data['reference'],data['numeric_label'])
        eligible=not cfg['reviews'] or data['reviews']['complete']
        metric.update(method_eligible=eligible,numeric_eligible=eligible)
        if not eligible:
            metric.update(developer_eligible=False,developer_reason='incomplete_historical_review_scope')
        selections[name]=s;metrics[name]=metric
        qualifications[name]=digest(q)
        if k is not None and len(s['ranking'])>=k and eligible:
            matched[name]=selection_metrics({'native_bus_factor':k,'units':[{'actor_ids':[a]} for a in s['ranking'][:k]],
                                             'unresolved_units':[]},data['reference'],data['numeric_label'])
    if k is not None and len(data['current_ranking'])>=k:
        matched['default']=selection_metrics({'native_bus_factor':k,'units':[{'actor_ids':[a]} for a in data['current_ranking'][:k]],
                                              'unresolved_units':[]},data['reference'],data['numeric_label'])
        matched['truck_factor']=tfmetric
    return {'name':data['name'],'repository':data['repository'],'run':data['run'],'elicitation':data['elicitation'],
            'numeric_label':data['numeric_label'],'reference':data['reference'],
            'selections':selections,'metrics':metrics,'qualification_hashes':qualifications,
            'matched_k':k,'matched_metrics':matched,
            'review_events':data['reviews']['eligible_review_events'],'review_complete':data['reviews']['complete'],
            'unknown_review_scopes':data['reviews']['unknown'], 'verified_review_file_proofs':len(data['reviews']['proofs'])}


def average(values):return math.fsum(values)/len(values) if values else None


def interval(deltas):
    if len(deltas)<2:return None
    rng=random.Random(3060)
    estimates=sorted(average(rng.choices(deltas,k=len(deltas))) for _ in range(2000))
    return [estimates[49],estimates[1949]]


def summarize_cohort(cases,methods):
    cases=sorted(cases,key=lambda r:r['name'])
    if len({r['name'] for r in cases})!=len(cases):raise ValueError('Dates are not independent repositories')
    numeric=[r for r in cases if all(r['metrics'][m]['numeric_eligible'] for m in methods)]
    developer=[r for r in cases if all(r['metrics'][m]['method_eligible'] and r['metrics'][m]['developer_eligible'] for m in methods)]
    bounded=[r for r in cases if all(r['metrics'][m]['method_eligible'] and f1_interval(r['metrics'][m]) is not None for m in methods)]
    result={'methods':list(methods),'numeric_n':len(numeric),'developer_n':len(developer),
            'numeric_repositories':[r['name'] for r in numeric],'developer_repositories':[r['name'] for r in developer],
            'scores':{m:{'macro_f1':average([r['metrics'][m]['f1'] for r in developer]),
                         'precision':average([r['metrics'][m]['precision'] for r in developer]),
                         'recall':average([r['metrics'][m]['recall'] for r in developer]),
                         'exact_developer_set_rate':average([r['metrics'][m]['exact_set'] for r in developer]),
                         'count_mae':average([r['metrics'][m]['numeric_absolute_error'] for r in numeric]),
                         'count_exact_rate':average([r['metrics'][m]['numeric_exact'] for r in numeric])} for m in methods},
            'differences':{},'bounded_n':len(bounded)}
    for comparator in methods[1:]:
        primary=methods[0]
        deltas=[r['metrics'][primary]['f1']-r['metrics'][comparator]['f1'] for r in developer]
        bounds=[(f1_interval(r['metrics'][primary])[0]-f1_interval(r['metrics'][comparator])[1],
                 f1_interval(r['metrics'][primary])[1]-f1_interval(r['metrics'][comparator])[0]) for r in bounded]
        result['differences'][comparator]={'f1_delta':average(deltas),'bootstrap_95ci':interval(deltas),
            'wins':sum(d>1e-12 for d in deltas),'ties':sum(abs(d)<=1e-12 for d in deltas),'losses':sum(d < -1e-12 for d in deltas),
            'identity_uncertainty_delta_bounds':[average([b[0] for b in bounds]),average([b[1] for b in bounds])],
            'wins_established_by_bounds':sum(b[0]>1e-12 for b in bounds),
            'losses_established_by_bounds':sum(b[1]<-1e-12 for b in bounds)}
    return result


def summaries(records):
    result=[]
    groups=[('three_method',('knowledge','truck_factor','default')),
            ('knowledge_vs_tf',('knowledge','truck_factor')),
            ('knowledge_vs_current',('knowledge','default')),
            ('review_ablation',('knowledge','implementation_only')),
            ('implementation_vs_tf',('implementation_only','truck_factor','default'))]
    groups.extend((name,(name,'truck_factor','default')) for name in CONFIGURATIONS if name not in ('knowledge','implementation_only'))
    for classification,label in [('primary',None),('reconstructed','month_start'),('reconstructed','month_midpoint'),
                                  ('reconstructed','month_end'),('reconstructed_legacy','legacy_cutoff')]:
        for stratum in ('all','baseline_prompted','independent'):
            cases=[r for r in records if r['run']['class']==classification and (label is None or r['run']['label']==label)
                   and (stratum=='all' or r['elicitation']==stratum)]
            for group,methods in groups:
                result.append({'comparison':group,'class':classification,'date_label':label,'elicitation':stratum,
                               **summarize_cohort(cases,methods)})
    return result


def tables(records):
    result=summaries(records);save(artifact_path(OUTPUT,'summary.json'),result)
    flat=[]
    for s in result:
        for method,values in s['scores'].items():
            flat.append({k:s[k] for k in ('comparison','class','date_label','elicitation','numeric_n','developer_n','bounded_n')}
                        | {'method':method,**values,'differences':s['differences']})
    write_csv(OUTPUT/'summary.csv',flat,list(flat[0]))
    rows=[]; matched=[]; reviews=[]
    for r in records:
        base={'name':r['name'],'class':r['run']['class'],'date_label':r['run']['label'],'snapshot':r['run']['snapshot'],
              'cutoff':r['run']['cutoff'],'elicitation':r['elicitation'],'numeric_label':r['numeric_label']}
        for method,m in r['metrics'].items():
            rows.append({**base,'method':method,**m,
                         'initial_coverage':r['selections'][method].get('initial_coverage'),
                         'eligible_files':r['selections'][method].get('eligible_files')})
        for method,m in r['matched_metrics'].items():matched.append({**base,'method':method,'k':r['matched_k'],**m})
        reviews.append({**base,'review_events':r['review_events'],'review_complete':r['review_complete'],
                        'unknown_review_scopes':len(r['unknown_review_scopes']),
                        'verified_review_file_proofs':r['verified_review_file_proofs'],
                        'review_only_owner_pairs':r['selections']['knowledge']['review_only_owner_pairs'],
                        'selection_changed':r['selections']['knowledge']['units']!=r['selections']['implementation_only']['units'],
                        'count_changed':r['selections']['knowledge']['native_bus_factor']!=r['selections']['implementation_only']['native_bus_factor']})
    for name,values in [('per_repository',rows),('matched_size',matched),('review_ablation',reviews)]:
        fields=list(dict.fromkeys(k for row in values for k in row))
        write_csv(artifact_path(OUTPUT,name+'.csv'),values,fields)
    return result


def run():
    freeze(); code=code_hashes()
    save(artifact_path(OUTPUT,'implementation.json'),{'code':code,'recorded_at':datetime.now(timezone.utc).isoformat(),
                                     'rules_frozen_sha256':sha(artifact_path(OUTPUT,'protocol.json'))})
    eligibility=read(artifact_path(OUTPUT,'eligibility.json'));allowed={e['name'] for e in eligibility if e['status']=='prepared'}
    records=[]
    for p in sorted((OUTPUT/'evidence').glob('*/*.json')):
        if p.parent.name not in allowed:continue
        data=read(p);identity=digest([sha(p),sha(artifact_path(OUTPUT,'protocol.json')),code])
        dest=OUTPUT/'comparisons'/data['name']/(data['run']['label']+'.json')
        if dest.exists() and read(dest).get('identity')==identity:
            record=read(dest)
        else:
            record=evaluate(data);record.update(identity=identity,code=code,evidence_sha256=sha(p),source_files=data['source_files'])
            save(dest,record)
        records.append(record)
        print(data['name'],data['run']['label'],'evaluated',flush=True)
    tables(records)
    return records


def audit():
    freeze();code=code_hashes()
    for p,expected in read(artifact_path(OUTPUT,'preservation.json'))['files'].items():
        if sha(p)!=expected:raise ValueError('Protected earlier artifact changed: '+p)
    records=[]
    eligibility=read(artifact_path(OUTPUT,'eligibility.json'))
    if len(eligibility)!=34 or len({e['name'] for e in eligibility})!=34:raise ValueError('Missing catalog repositories')
    for p in sorted((OUTPUT/'comparisons').glob('*/*.json')):
        saved=read(p);ep=OUTPUT/'evidence'/saved['name']/(saved['run']['label']+'.json');data=read(ep)
        if saved['code']!=code or sha(ep)!=saved['evidence_sha256']:raise ValueError('Stale execution')
        for source,expected in saved['source_files'].items():
            if sha(result_path(source))!=expected:raise ValueError('Evidence input changed')
        replay=evaluate(data)
        if any(saved[k]!=v for k,v in replay.items()):raise ValueError('Model/metric replay differs: '+str(p))
        records.append(saved)
    if summaries(records)!=read(artifact_path(OUTPUT,'summary.json')):raise ValueError('Aggregate replay differs')
    for e in eligibility:
        if e['status']=='prepared' and sum(r['name']==e['name'] for r in records)!=e['runs_prepared']:
            raise ValueError('Prepared date not evaluated')
    for path,expected in read(artifact_path(OUTPUT,'report_artifacts.json')).items():
        if sha(result_path(path))!=expected:raise ValueError('Report artifact changed: '+path)
    result={'status':'passed','repositories_accounted_for':34,'repositories_prepared':sum(e['status']=='prepared' for e in eligibility),
            'snapshot_runs':len(records),'model_metric_replays':len(records)*9,'model_calls':0,
            'protocol_sha256':sha(artifact_path(OUTPUT,'protocol.json')),'code':code}
    save(artifact_path(OUTPUT,'audit.json'),result);print(json.dumps(result,indent=2));return result


# Report and figures

LABELS={'knowledge':'RepoAtlas Coverage','truck_factor':'Truck-Factor',
        'implementation_only':'RepoAtlas Coverage (implementation only)',
        'relative_025':'RepoAtlas Coverage (threshold 0.25)',
        'relative_075':'RepoAtlas Coverage (threshold 0.75)',
        'reviews_1':'RepoAtlas Coverage (1 reviewed PR)',
        'reviews_3':'RepoAtlas Coverage (3 reviewed PRs)',
        'all_files':'RepoAtlas Coverage (all tracked files)'}
VARIANT_LABELS={'knowledge':'Default','implementation_only':'Implementation only',
                'relative_025':'Threshold 0.25','relative_075':'Threshold 0.75',
                'reviews_1':'1 reviewed PR','reviews_3':'3 reviewed PRs','all_files':'All tracked files'}


def method_label(method):
    return LABELS[method]

def fmt(v):return '—' if v is None else f'{v:.3f}'

def table(headers,rows):
    return '\n'.join(['| '+' | '.join(headers)+' |','|'+'---|'*len(headers),
                      *['| '+' | '.join(str(v) for v in row)+' |' for row in rows]])

def report():
    summaries=read(artifact_path(OUTPUT,'summary.json'));eligibility=read(artifact_path(OUTPUT,'eligibility.json'))
    records=[read(p) for p in sorted((OUTPUT/'comparisons').glob('*/*.json'))]
    def get(group='knowledge_vs_tf',date='month_midpoint',stratum='all'):
        return next(s for s in summaries if s['comparison']==group and s['date_label']==date and s['elicitation']==stratum)
    headline=get(); methods=headline['methods']
    midpoint={r['name']:r for r in records if r['run']['label']=='month_midpoint'}
    paired=[midpoint[n] for n in headline['developer_repositories']]
    variants=[get(g) for g in ('three_method','implementation_vs_tf','relative_025','relative_075','reviews_1','reviews_3','all_files')]
    figure = OUTPUT/'figures/repoAtlas_v_truckFactor.png'
    rows=[[LABELS[m],fmt(headline['scores'][m]['macro_f1']),fmt(headline['scores'][m]['precision']),
           fmt(headline['scores'][m]['recall']),fmt(headline['scores'][m]['count_mae'])] for m in methods]
    text=['# RepoAtlas Coverage versus Truck-Factor','',
          '**RepoAtlas Coverage is the file-knowledge and substitution-aware RepoAtlas method evaluated here. Truck-Factor is the external baseline.**','',
          '**Exploratory historical reconstruction. No LLM judge is used.**','',
          f"Screened 34 repositories; prepared {sum(e['status']=='prepared' for e in eligibility)}. Evaluated {len(records)} snapshot/date runs. Verified original-snapshot cohort: 0; these results cannot be presented as exact historical replication.",'',
          f"Developer scores below use the same **{headline['developer_n']} repositories** for both methods. Count scores use the same **{headline['numeric_n']} repositories**; missing developer references do not prevent numeric scoring.",'',
          table(['Method','F1 ↑','Precision','Recall','Count MAE ↓'],rows),'']
    if figure.is_file():
        text += ['![RepoAtlas Coverage and Truck-Factor accuracy on the same 11 repositories](figures/repoAtlas_v_truckFactor.png)', '']
    paired_csv = artifact_path(OUTPUT, 'repoAtlas_v_truckFactor.csv')
    paired_summary = artifact_path(OUTPUT, 'repoAtlas_v_truckFactor_summary.csv')
    if paired_csv.is_file() and paired_summary.is_file():
        text += ['[Paired repository data](repoAtlas_v_truckFactor.csv) · [Paired summary](tables/repoAtlas_v_truckFactor_summary.csv)', '']
    text += ['## Paired differences and uncertainty', '']
    for m,d in headline['differences'].items():
        text.append(f"RepoAtlas Coverage versus {LABELS[m]}: mean F1 difference **{fmt(d['f1_delta'])}**, paired repository bootstrap 95% interval **{d['bootstrap_95ci']}**; wins/ties/losses **{d['wins']}/{d['ties']}/{d['losses']}**. Identity uncertainty bounds across {headline['bounded_n']} repositories: {d['identity_uncertainty_delta_bounds']}. These bounds are not confidence intervals.")
    text+=['','## Review contribution','']
    review=get('review_ablation');cases=list(midpoint.values())
    text += [f"At midpoint, {sum(r['review_events']>0 for r in cases)} repositories contain surviving submitted reviews; {sum(r['review_complete'] for r in cases)} have fully usable review scope under the strict rule. Verified inline file proofs: {sum(r['verified_review_file_proofs'] for r in cases)}. Review-only qualified owner/file pairs: {sum(r['selections']['knowledge']['review_only_owner_pairs'] for r in cases)}.",
             f"The RepoAtlas Coverage review ablation compares its full and implementation-only variants on developer n={review['developer_n']}, numeric n={review['numeric_n']}; F1 difference {fmt(review['differences']['implementation_only']['f1_delta'])}. No change does not demonstrate that reviews lack value: these older snapshots have very sparse formal review evidence.",'',
             'Generic approvals without historical patch scope remain unknown. Partial-evidence RepoAtlas Coverage runs are retained for inspection but excluded from full-variant point accuracy. Its implementation-only variant can still be scored. File-specific inline proof establishes only the named file, not expertise in every PR file.','',
             '## Planned variants and date sensitivity','',
             table(['RepoAtlas Coverage variant','Developer n','Numeric n','F1','Count MAE'],[[VARIANT_LABELS[s['methods'][0]],s['developer_n'],s['numeric_n'],fmt(s['scores'][s['methods'][0]]['macro_f1']),fmt(s['scores'][s['methods'][0]]['count_mae'])] for s in variants]),'',
             '## Disagreements','']
    for comparator in ('truck_factor',):
        ordered=sorted(paired,key=lambda r:(r['metrics']['knowledge']['f1']-r['metrics'][comparator]['f1'],r['name']))
        examples=[]
        if ordered:
            examples=[ordered[0],ordered[-1]] if ordered[0]!=ordered[-1] else ordered
        for r in examples:
            data=read(OUTPUT/'evidence'/r['name']/'month_midpoint.json')
            def names(method):
                return ', '.join(data['actors'].get(a,{}).get('name') or data['actors'].get(a,{}).get('username') or a
                                 for a in r['metrics'][method]['selected_actor_ids']) or '(none)'
            text.append(f"- **{r['name']}** versus {LABELS[comparator]}: RepoAtlas Coverage F1 {fmt(r['metrics']['knowledge']['f1'])}, comparator {fmt(r['metrics'][comparator]['f1'])}. RepoAtlas Coverage selects {names('knowledge')}; {LABELS[comparator]} selects {names(comparator)}. Reference: {', '.join(p['name'] for p in r['reference']['people'])}.")
    text+=['','## Eligibility and limitations','',table(['Repository','Status','Reason'],[[e['name'],e['status'],e.get('reason') or ''] for e in eligibility]),'',
           'Qualifications are declared proxies, not validated expertise thresholds. Coverage uses fixed native baseline files, qualification freezes before removal, and remaining implementers or reviewers can substitute. The deterministic greedy estimate is not guaranteed to be the minimum removal set. Initial gaps and valid zero outputs remain in scoring.','',
           'Truck-Factor retains its native author groups, aliases, file filters, and unchanged JAR, with Linguist disabled as in the earlier experiment. RepoAtlas Coverage is the proposed RepoAtlas variant evaluated here; this experiment does not change the application default. File manifests are extracted through the unchanged baseline classes and checked against its reported file percentages.','',
           'The benchmark already informed model design. Older maintainer labels were baseline-prompted; independent reference strata are in summary.csv. Identity uncertainty, unknown review scope, deleted records, and reconstructed snapshots limit conclusions. Exact snapshot paths do not transfer credit through heuristic renames; squash, coauthor, and merge-only history remain limitations.','',
           'Primary developer accuracy uses fully resolved identities; additional bounds retain identity uncertainty. Cohorts can differ between variants, so their averages alone do not rank configurations. Matched-size results are in tables/matched_size.csv and use native Truck-Factor’s resolved selection size, never the reference count. No inferential significance claim or parameter tuning is made.','',
           'The model’s own coverage curves and removal traces explain the algorithm and are not independent evidence of superiority. Every run’s file owners and removal steps are in comparisons/; underlying event IDs and review proofs are in evidence/.','',
           '## Method names and reproducibility','',
           'This report selects the existing `knowledge_vs_tf` comparison: RepoAtlas Coverage (`knowledge`) versus Truck-Factor (`truck_factor`). It does not claim to represent every earlier experiment. Frozen audit records and numerical exports retain all originally evaluated methods for provenance; the report summarizes this comparison and the planned Coverage variants. `replay/method_labels.json` maps the displayed methods to names. No selections, weights, cohorts, scores, or uncertainty were changed.','',
           '## Reproduce','',
           '```sh\nrtk proxy .venv/bin/python -m evaluation reviews\nrtk proxy .venv/bin/python -m evaluation prepare\nrtk proxy .venv/bin/python -m evaluation run\nrtk proxy .venv/bin/python -m evaluation.bus_factor.knowledge figure\nrtk proxy .venv/bin/python -m evaluation report\nrtk proxy .venv/bin/python -m evaluation audit\n```']
    (OUTPUT/'report.md').write_text('\n'.join(text)+'\n')
    save(artifact_path(OUTPUT,'method_labels.json'),{'family':'RepoAtlas','methods':LABELS,
         'repoatlas_variants':['knowledge'],'external_baselines':['truck_factor']})
    artifacts=[OUTPUT/'report.md',artifact_path(OUTPUT,'method_labels.json'),*[p for p in (figure, figure.with_suffix('.svg')) if p.is_file()],*OUTPUT.glob('*.csv'),*(OUTPUT/'tables').glob('*.csv'),artifact_path(OUTPUT,'summary.json'),artifact_path(OUTPUT,'eligibility.json'),
               *[OUTPUT/'comparisons'/r['name']/(r['run']['label']+'.json') for r in records]]
    save(artifact_path(OUTPUT,'report_artifacts.json'),{str(p):sha(p) for p in artifacts})
    return OUTPUT/'report.md'


METHODS = ("RepoAtlas Coverage", "Truck-Factor")
REPOSITORY_COUNT = 11
METRICS = (
    ("Macro F1", "f1", False),
    ("Macro recall", "recall", False),
    ("Exact developer-set accuracy", "exact_set", True),
    ("Exact count accuracy", "numeric_exact", True),
)


def chart_data(path):
    import pandas as pd

    by_repository = defaultdict(dict)
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            repo, method = row["name"], row["method"]
            if row["date_label"] != "month_midpoint" or method not in METHODS:
                raise ValueError(f"Unexpected date or method for {repo}: {row['date_label']}, {method}")
            if method in by_repository[repo]:
                raise ValueError(f"Duplicate row for {repo}: {method}")
            for field in ("developer_eligible", "numeric_eligible", "method_eligible"):
                if row[field].casefold() != "true":
                    raise ValueError(f"Ineligible row for {repo}: {method} ({field})")
            by_repository[repo][method] = row
    if len(by_repository) != REPOSITORY_COUNT:
        raise ValueError(f"Expected {REPOSITORY_COUNT} repositories, got {len(by_repository)}")
    for repo, pair in by_repository.items():
        if set(pair) != set(METHODS) or len({row["snapshot"] for row in pair.values()}) != 1:
            raise ValueError(f"Expected both methods on the same snapshot for {repo}")

    values = []
    for method in METHODS:
        rows = [pair[method] for pair in by_repository.values()]
        for metric, field, exact in METRICS:
            if exact:
                flags = [row[field].casefold() for row in rows]
                if not set(flags) <= {"true", "false"}:
                    raise ValueError(f"Expected True or False in {field} for {method}")
                matches = flags.count("true")
                score = matches / len(rows)
                label = f"{score:.1%} ({matches}/{len(rows)})"
            else:
                scores = [float(row[field]) for row in rows]
                if not all(0 <= score <= 1 for score in scores):
                    raise ValueError(f"Expected scores from 0 to 1 in {field} for {method}")
                score = mean(scores)
                label = f"{score:.1%}"
            values.append(dict(Metric=metric, Score=score, Method=method, Label=label))
    return pd.DataFrame(values)


def render(data, output_stem):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import PercentFormatter
    import seaborn as sns

    sns.set_theme(style="whitegrid", font="DejaVu Sans")
    fig, ax = plt.subplots(figsize=(10, 4.6))
    fig.subplots_adjust(left=.282, right=.96, bottom=.16, top=.73)
    ink, muted = "#162538", "#475569"
    sns.barplot(
        data=data, x="Score", y="Metric", hue="Method",
        order=[metric for metric, _, _ in METRICS], hue_order=list(METHODS),
        palette=dict(zip(METHODS, ("#00786d", "#566c86"))), saturation=1,
        errorbar=None, width=.58, gap=.14, ax=ax,
    )
    for method, bars in zip(METHODS, ax.containers):
        labels = data.loc[data["Method"] == method, "Label"].tolist()
        ax.bar_label(bars, labels=labels, padding=6, color=ink, fontsize=10)
    handles, labels = ax.get_legend_handles_labels()
    ax.get_legend().remove()
    fig.legend(handles, labels, loc="upper left", bbox_to_anchor=(.054, .838),
               ncol=2, frameon=False, fontsize=10, columnspacing=2)
    fig.text(.065, .925, "RepoAtlas Coverage vs. Truck-Factor", fontsize=20,
             color=ink, fontweight="bold", va="top")
    ax.set(xlim=(0, 1.12), xticks=[0, .25, .5, .75, 1], xlabel="", ylabel="")
    ax.xaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    ax.grid(axis="y", visible=False)
    ax.grid(axis="x", color="#e2e8f0")
    ax.set_axisbelow(True)
    ax.tick_params(length=0, pad=8, labelsize=9.8, labelcolor=muted)
    sns.despine(ax=ax, left=True, bottom=True)
    output_stem.parent.mkdir(parents=True, exist_ok=True)
    for suffix in (".png", ".svg"):
        path = output_stem.with_suffix(suffix)
        fig.savefig(path, dpi=190, facecolor="white")
        print(path)
    plt.close(fig)


def figure_main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=artifact_path(OUTPUT, "repoAtlas_v_truckFactor.csv"))
    parser.add_argument("--output-stem", type=Path, default=OUTPUT / "figures/repoAtlas_v_truckFactor")
    args = parser.parse_args(argv)
    render(chart_data(args.csv), args.output_stem)

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    prepare_command = commands.add_parser("prepare")
    prepare_command.add_argument("--workers", type=int, default=2)
    for action in ("run", "report", "audit", "reviews"):
        commands.add_parser(action)
    figure = commands.add_parser("figure")
    figure.add_argument("--csv", type=Path, default=artifact_path(OUTPUT, "repoAtlas_v_truckFactor.csv"))
    figure.add_argument("--output-stem", type=Path, default=OUTPUT / "figures/repoAtlas_v_truckFactor")
    args = parser.parse_args(argv)
    if args.action == "prepare":
        prepare(args.workers)
    elif args.action == "figure":
        render(chart_data(args.csv), args.output_stem)
    else:
        {"run": run, "report": report, "audit": audit, "reviews": recover_reviews}[args.action]()


if __name__ == "__main__":
    historical_cli = {
        "knowledge_plot_repoatlas_vs_truckfactor": figure_main,
        "knowledge_protocol": lambda: print(digest(freeze())),
    }
    module_name = __spec__.name.rsplit(".", 1)[-1] if __spec__ else "knowledge"
    historical_cli.get(module_name, main)()
