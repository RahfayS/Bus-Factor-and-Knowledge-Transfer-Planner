"""Write the BFSig review ablation, signal ablation, identity audit, and comparison CSVs."""

import argparse
import collections
import csv
import json
from pathlib import Path
import re
from statistics import mean
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from utils import OUTPUT, REFERENCE, WORK


def write_review_ablation(output, rows, provenance, exact_paths, same_second):
    cols = ['survey_row','repository','survey_target','snapshot_target','snapshot_sha','snapshot_cutoff_utc',
            'reference_bf','reference_logins','native_files','files_with_joined_review_evidence',
            'distinct_joined_review_prs','review_only_qualified_owner_file_pairs','commits_only_predictions',
            'commits_plus_archive_reviews_predictions','f1_commits_only','f1_commits_plus_archive_reviews',
            'f1_difference','f1_with_reviews_exact_paths_only','f1_with_reviews_same_second_join']
    repo_keys = {'quarkusio/quarkus':'quarkus','apache/flink':'flink','JetBrains/compose-multiplatform':'compose-jb'}
    data = []
    for r, exact, second in zip(rows,exact_paths,same_second,strict=True):
        assert r['survey_row']==exact['survey_row']==second['survey_row']
        a,b=r['commits_only'],r['commits_plus_archive_reviews']
        f1a,f1b=a['f1'],b['f1']
        for config in (a,b):
            predicted = {v.casefold() for v in config['predictions']}
            truth = {v.casefold() for v in r['reference_logins']}
            if config['f1'] is not None:
                assert abs(2*len(predicted&truth)/(len(predicted)+len(truth))-config['f1'])<1e-12
        prov=provenance[repo_keys[r['repository']]]
        details={k:r[k] for k in cols if k in r}
        details.update(snapshot_sha=prov['sha'],snapshot_cutoff_utc=prov['cutoff'],
                       reference_logins='; '.join(r['reference_logins']),
                       review_only_qualified_owner_file_pairs=b['review_only_owner_pairs'],
                       commits_only_predictions='; '.join(a['predictions']),
                       commits_plus_archive_reviews_predictions='; '.join(b['predictions']),
                       f1_commits_only=f1a,f1_commits_plus_archive_reviews=f1b,
                       f1_difference=None if f1a is None or f1b is None else f1b-f1a,
                       f1_with_reviews_exact_paths_only=exact['commits_plus_archive_reviews']['f1'],
                       f1_with_reviews_same_second_join=second['commits_plus_archive_reviews']['f1'])
        data.append(details)
    out=output / 'bfsig-repoatlas-review-ablation.csv'
    with out.open('w',encoding='utf-8',newline='') as f:
        writer=csv.DictWriter(f,cols)
        writer.writeheader()
        writer.writerows(data)
    assert len(list(csv.DictReader(out.open()))) == 8
    for row in data:
        print(row['survey_row'], row['commits_only_predictions'],row['f1_commits_only'],row['f1_commits_plus_archive_reviews'],
              row['f1_with_reviews_exact_paths_only'],row['f1_with_reviews_same_second_join'],
              row['distinct_joined_review_prs'],row['review_only_qualified_owner_file_pairs'])
    paired=[r for r in data if r['f1_difference'] is not None]
    print('PAIRED',len(paired),[mean(r[col] for r in paired) for col in ('f1_commits_only','f1_commits_plus_archive_reviews','f1_difference')])
    print(provenance)


def write_six_signal_results(output, study):
    rows = sorted(
        (dict(row, variants=dict(row['variants'])) for row in study['rows']),
        key=lambda row: row['row'],
    )
    assert len(rows)==95 and len({r['row'] for r in rows})==95 and all(r['eligible'] for r in rows)
    assert len({r['repository'] for r in rows})==5
    bfsig='bfsig_jetbrains_betweenness'
    for r in rows:
        n=r['workbook_bfsig']
        e=abs(n-r['label'])
        r['variants']['bfsig_published_workbook']={'count':n,'error':e,'nae':e/max(1,r['label'])}
        assert bfsig in r['variants']
    variants=list(rows[0]['variants'])
    assert len(variants)==15
    assert all(set(r['variants'])==set(variants) for r in rows)

    def write(file, values):
        fields=list(dict.fromkeys(key for row in values for key in row))
        with (output / file).open('w',encoding='utf-8',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=fields)
            writer.writeheader()
            writer.writerows(values)
        with (output / file).open(encoding='utf-8',newline='') as f:
            assert len(list(csv.DictReader(f)))==len(values)

    detail=[]
    for r in rows:
        p=study['provenance'][r['project']]
        for variant,v in r['variants'].items():
            assert v['error']==abs(v['count']-r['label'])
            if 'f1' in v:assert 0<=v['f1']<=v['f1_upper']<=1
            detail.append({'survey_row':r['row'],'repository':r['repository'],'survey_target':r['survey_target'],
                           'snapshot_target':r['target'] or 'Whole Project','replication_head_sha':p['snapshot'],
                           'cutoff_utc':p['cutoff'],'target_files':r['files'],'reference_bf':r['label'],
                           'variant':variant,'predicted_bf':v['count'],'absolute_count_error':v['error'],
                           'normalized_absolute_error':v['nae'],'developer_set_f1_lower':v.get('f1'),
                           'developer_set_f1_upper':v.get('f1_upper'),'unverified_selected':v.get('unverified_selected'),
                           'predicted_developers':'; '.join(v.get('prediction',[])) if 'f1' in v else ''})
    write('bfsig-six-signal-per-response.csv',detail)

    summary=[]
    groups={'all':rows,'whole_project':[r for r in rows if not r['target']],
            'subfolders':[r for r in rows if r['target']]}
    for group,cohort in groups.items():
        for variant in variants:
            results=[r['variants'][variant] for r in cohort]
            frows=[v for v in results if 'f1' in v]
            summary.append({'scope':group,'variant':variant,'count_responses':len(results),
                            'count_mae':mean(v['error'] for v in results),
                            'mean_normalized_absolute_error_untrimmed':mean(v['nae'] for v in results),
                            'exact_counts':sum(v['error']==0 for v in results),
                            'developer_responses':len(frows),
                            'developer_macro_f1_lower':mean(v['f1'] for v in frows) if frows else None,
                            'developer_macro_f1_upper':mean(v['f1_upper'] for v in frows) if frows else None,
                            'developer_responses_with_unverified_selections':sum(v['unverified_selected']>0 for v in frows),
                            'count_mae_change_vs_all_six':mean(r['variants'][variant]['error']-r['variants']['full']['error'] for r in cohort)})
    write('bfsig-six-signal-summary.csv',summary)

    evidence=[]
    for p,x in study['provenance'].items():
        for c,counts in x['signals'].items():
            evidence.append({'repository':next(r['repository'] for r in rows if r['project']==p),
                             'signal':c,'observed_events':counts.get('observed',0),
                             'scoped_events':counts.get('scoped',counts.get('scoped_inline_comments',0)),
                             'scope_count_unit':'linked inline comments' if c=='reviews' else 'events',
                             'scoped_files':counts['scoped_files'],'qualified_actor_file_pairs':counts['qualified_actor_file_pairs'],
                             'pr_scopes_from_merge_commit':x['pr_file_scope_sources'].get('merge_sha',0),
                             'pr_scopes_from_head_commit_only':x['pr_file_scope_sources'].get('head_sha_partial',0),
                             'unclassified_conversation_comments':x['unclassified_conversation_comments']})
    write('bfsig-six-signal-evidence-coverage.csv',evidence)
    assert len(detail)==1425 and len(summary)==45 and len(evidence)==30
    assert sum('f1' in r['variants']['full'] for r in rows)==8
    for x in summary:
     if x['scope']=='all':print(x['variant'],round(x['count_mae'],3),x['developer_macro_f1_lower'],x['developer_macro_f1_upper'])


def read_survey_rows(archive, repos):
    shared = [''.join(t.text or '' for t in node.findall('.//{*}t'))
              for node in ET.fromstring(archive.read('xl/sharedStrings.xml')).findall('{*}si')]
    rows = []
    for xmlrow in ET.fromstring(archive.read('xl/worksheets/sheet1.xml')).findall('.//{*}row'):
        row = {}
        for cell in xmlrow.findall('{*}c'):
            value = cell.findtext('{*}v')
            if value is not None:
                row[re.match(r'[A-Z]+', cell.get('r'))[0]] = shared[int(value)] if cell.get('t') == 's' else value
        if row.get('A') in repos:
            rows.append(row)
    return rows


def write_identity_audit(output, data):
    repos = {'quarkus': 'quarkusio/quarkus', 'flink': 'apache/flink',
             'compose-jb': 'JetBrains/compose-multiplatform',
             'mybatis-3': 'mybatis/mybatis-3', 'elasticsearch': 'elastic/elasticsearch'}
    verified = json.loads((REFERENCE / 'identity-verified.json').read_text())
    profiles = json.loads((REFERENCE / 'github-profiles.json').read_text())
    for key, login in {
        'quarkus|Erin Schnabel': 'ebullient',
        'flink|Nico Kruber': 'NicoK', 'flink|David Moravek': 'dmvk',
        'flink|Stephan Ewen': 'StephanEwen', 'flink|Till Rohrmann': 'tillrohrmann',
        'compose-jb|Nikolai Rykunov': 'Walingar',
    }.items():
        verified[key] = profiles[login][:4]

    candidate_names = {
        'Erin': 'Erin Schnabel', 'Georgios': 'Georgios Adriakanis', 'Guillaume': 'Guillaume Smet',
        'Stuart': 'Stuart Douglas',
    }
    extra_candidates = {
        'Max': ('Max Rydahl Andersen', 'maxandersen'),
        'Sanne': ('Sanne Grinovero', 'Sanne'),
        'Yoann': ('Yoann Rodière', 'yrodiere'),
    }
    sources = {
        'quarkus|Erin Schnabel': 'https://github.com/quarkusio/quarkusio.github.io/blob/main/_data/authors.yaml',
        'compose-jb|Nikolai Rykunov': 'https://github.com/JetBrains/jewel/issues/97',
    }
    notes = {
        'quarkus|Georgios Adriakanis': 'Spelling normalized to Georgios Andrianakis.',
        'quarkus|Philip Kruger': 'Spelling normalized to Phillip Kruger.',
        'flink|Xinotng Song': 'Transposed letters normalized to Xintong Song.',
        'compose-jb|dima.avdeev': 'Same account ID as Dima Avdeev.',
        'compose-jb|Alexey Tsvetkov': 'Verified contributor account. A historical author address also contains altsvetkov. The account behind that string was unconfirmed.',
    }
    with ZipFile(data / 'bfsig.xlsx') as archive:
        rows = read_survey_rows(archive, repos)

    def classify(project, raw):
        raw = raw.strip()
        if not raw:
            return [], False
        if project in {'mybatis-3', 'elasticsearch'}:
            return [(raw, 'non_person')], False
        if raw.startswith('Apache Flink PMCs'):
            names = raw.split('including ', 1)[1].rsplit(', and etc.', 1)[0]
            return [('Apache Flink PMCs … and etc.', 'incomplete_group')] + [(n.strip(), '') for n in names.split(',')], False
        if raw.casefold().startswith(('sorry', 'none,', 'na:', 'no bus factors')) or raw == '-':
            return [(raw, 'non_person')], False
        return [(n.strip(), '') for n in raw.split(',') if n.strip()], True

    def lookup(project, label, reason):
        key = project + '|' + label
        if reason:
            return (reason, '', '', '', '', '', 'Response supplies no complete individual identity.')
        if key in verified:
            name, login, account_id, url = verified[key]
            status = 'candidate' if label in {'Chong Wu', 'Alexander Marinovsky'} else 'verified'
            note = notes.get(key, '')
            if label == 'Chong Wu':
                note = 'Jark Wu is verified as wuchong. The workbook spelling Chong Wu could not be independently tied to him.'
            if label == 'Alexander Marinovsky':
                note = 'Alexander Maryanovsky is a verified Compose contributor. The workbook surname differs and the attribution remains probable.'
            return status, name, login, account_id, 'https://github.com/' + login, sources.get(key, url), note
        if label in candidate_names:
            _, name, login, account_id, profile, url, _ = lookup(project, candidate_names[label], '')
            return 'candidate', name, login, account_id, profile, url, 'The survey supplied only a first name.'
        if label in extra_candidates:
            name, login = extra_candidates[label]
            url = 'https://github.com/' + login
            return 'candidate', name, login, '', url, 'https://quarkus.io/1000contributors/', 'The survey supplied only a first name.'
        if label == 'Sergei':
            return 'unresolved', '', '', '', '', 'https://quarkus.io/1000contributors/', 'Several Quarkus contributors have similar first names.'
        raise ValueError(key)

    seen = {}
    stats = collections.defaultdict(collections.Counter)
    for row in rows:
        project = row['A']
        labels, individually_listed = classify(project, row.get('L', ''))
        resolved = []
        for label, reason in labels:
            trace = lookup(project, label, reason)
            seen[project, label] = trace
            resolved.append(trace)
        all_verified = bool(resolved) and individually_listed and all(t[0] == 'verified' for t in resolved)
        c = stats[project]
        c['rows'] += 1
        c['verified_names_rows'] += all_verified
        c['count_consistent_verified_rows'] += all_verified and len({t[3] for t in resolved}) == float(row['J'])
        c['count_consistent_verified_project_rows'] += all_verified and len({t[3] for t in resolved}) == float(row['J']) and row['G'].casefold() == 'whole project'

    out = output / 'bfsig-github-identity-audit.csv'
    with out.open('w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow(['repository', 'survey_label', 'status', 'matched_name', 'github_login',
                         'github_account_id', 'profile_url', 'evidence_url', 'notes'])
        for (project, label), trace in sorted(seen.items(), key=lambda item: (repos[item[0][0]].casefold(), item[0][1].casefold())):
            writer.writerow([repos[project], label, *trace])
    with out.open(newline='', encoding='utf-8') as f:
        audit = list(csv.DictReader(f))
    assert len(audit) == len(seen) and all(r['github_account_id'] and r['evidence_url'] for r in audit if r['status'] == 'verified')
    print(collections.Counter(r['status'] for r in audit))
    print(collections.Counter(r['repository'] for r in audit if r['status'] == 'verified'))
    print('unique verified accounts', len({r['github_account_id'] for r in audit if r['status'] == 'verified'}))
    print(dict(stats))


def write_truckfactor_comparison(output, scores, study):
    rows = [dict(row) for row in scores]
    baseline = {row["row"]: row for row in study["rows"]}
    variants = {"repoatlas_commits": "only_main_commits", "repoatlas_all_six": "full",
                "bfsig_aligned": "bfsig_jetbrains_betweenness"}
    metrics = {"bf": "count", "absolute_count_error": "error",
               "developer_set_f1_lower": "f1", "developer_set_f1_upper": "f1_upper"}
    for row in rows:
        reference = baseline[row["survey_row"]]
        assert row["reference_bf"] == reference["label"] and row["native_files"] == reference["files"]
        for label, variant in variants.items():
            score = reference["variants"][variant]
            for target, metric in metrics.items():
                if metric in score:
                    row[f"{label}_{target}"] = score[metric]
        row["bfsig_workbook_bf"] = reference["workbook_bfsig"]
    fields = list(dict.fromkeys(field for row in rows for field in row))
    with (output / "bfsig-repoatlas-truck-factor-comparison.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["identity-audit"])
    parser.add_argument("--data-dir", type=Path, default=WORK)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    args = parser.parse_args()
    output = args.output_dir.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    write_identity_audit(output, args.data_dir.expanduser().resolve())
