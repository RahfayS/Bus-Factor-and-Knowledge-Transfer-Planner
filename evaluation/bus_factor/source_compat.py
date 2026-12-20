"""Resolve historical module names and source paths for frozen evaluations."""
from pathlib import Path
import hashlib
import importlib
import importlib.abc
import importlib.util
import json
import sys

ROOT = Path(__file__).resolve().parents[1]
_installed = False

PACKAGE_ALIASES = {
    'latest': 'bus_factor',
    'rq2': 'signal_abalation',
    'shared': 'bus_factor',
}
BUS_FACTOR_SOURCES = {'KnowledgeManifest.java', 'reference_decisions.json'}
TRANSFER_MODULES = {'transfer_judge', 'transfer_readiness'}
KNOWLEDGE_MODULES = {
    'knowledge_comparison', 'knowledge_coverage', 'knowledge_evidence', 'knowledge_layout',
    'knowledge_plot_repoatlas_vs_truckfactor', 'knowledge_protocol', 'knowledge_report',
}
REFERENCE_MODULES = {
    'historical_baseline', 'historical_temporal', 'reference_baseline',
    'reference_comparison', 'reference_recovery',
}
SIGNAL_MODULES = {'audit', 'common', 'evidence', 'model', 'report', 'study'}
SIGNAL_ENTRY_EXPORTS = {
    ('__main__',): {'main': 'main'},
    ('dashboard', '__main__'): {
        'main': 'dashboard_main', 'BENCHMARK': 'BENCHMARK', 'OUTPUT': 'DASHBOARD_OUTPUT',
        'SIGNALS': 'SIGNALS', 'replay': 'replay_dashboard', 'score': 'dashboard_score',
        'summarize': 'summarize_dashboard',
    },
}


def current_path(path):
    """Translate a former source location to its study folder."""
    path = Path(path)
    absolute = ROOT.parent / path
    if '..' in path.parts or not absolute.is_relative_to(ROOT):
        return path
    relative = absolute.relative_to(ROOT)
    if len(relative.parts) == 1 and relative.name in BUS_FACTOR_SOURCES:
        return ROOT / 'bus_factor' / relative
    if relative.parts and relative.parts[0] in PACKAGE_ALIASES:
        return ROOT / PACKAGE_ALIASES[relative.parts[0]] / Path(*relative.parts[1:])
    return path


def verify_layout():
    manifest = json.loads(Path(__file__).with_name('relocations.json').read_text())
    for name, expected in manifest.get('layout_files', {}).items():
        path = current_path(ROOT.parent/name)
        if not path.is_relative_to(ROOT) or '..' in Path(name).parts:
            raise ValueError('Layout checksum path outside evaluation')
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError('Relocation bootstrap changed: '+name)
    runtime_names = {'config.py', 'run_pipeline.py', 'pyproject.toml', 'uv.lock',
                     'data_preprocessing/generate_clusters.py'}
    for name, expected in manifest.get('runtime_files', {}).items():
        if name not in runtime_names:
            raise ValueError('Unrecognized runtime fingerprint path')
        if hashlib.sha256(current_path(ROOT.parent/name).read_bytes()).hexdigest() != expected:
            raise ValueError('Current runtime source changed: '+name)

class LegacyFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith('evaluation.'):
            return None
        _, name, *submodules = fullname.split('.')
        signal_package = name in {'signal_abalation', 'rq2'}
        if signal_package and submodules == ['dashboard']:
            return importlib.util.spec_from_loader(fullname, loader=None, is_package=True)
        entry_exports = SIGNAL_ENTRY_EXPORTS.get(tuple(submodules)) if signal_package else None
        legacy_module = name if not submodules else None
        if name in {'bus_factor', 'latest', 'shared'} and len(submodules) == 1:
            legacy_module = submodules[0]
        if legacy_module in KNOWLEDGE_MODULES:
            canonical = 'evaluation.bus_factor.knowledge'
        elif legacy_module in REFERENCE_MODULES:
            canonical = 'evaluation.bus_factor.reference'
        elif fullname in {'evaluation.reproduce', 'evaluation.bus_factor.replay', 'evaluation.knowledge_transfer.replay'}:
            canonical = 'evaluation.replay_bundle'
        elif signal_package and (
            (len(submodules) == 1 and submodules[0] in SIGNAL_MODULES)
            or entry_exports is not None
        ):
            canonical = 'evaluation.signal_abalation.signal'
        elif name in PACKAGE_ALIASES:
            canonical = '.'.join(('evaluation', PACKAGE_ALIASES[name], *submodules))
        elif not submodules and name + '.py' in BUS_FACTOR_SOURCES:
            canonical = 'evaluation.bus_factor.' + name
        elif not submodules and name in TRANSFER_MODULES:
            canonical = 'evaluation.knowledge_transfer.' + name
        else:
            return None
        spec = importlib.util.find_spec(canonical)
        if spec is not None:
            alias = importlib.util.spec_from_loader(
                fullname, StudyAliasLoader(spec, entry_exports), origin=spec.origin,
                is_package=spec.submodule_search_locations is not None,
            )
            alias.has_location = spec.has_location
            return alias


class StudyAliasLoader(importlib.abc.Loader):
    def __init__(self, spec, exports=None):
        self.spec = spec
        self.exports = exports

    def exec_module(self, module):
        canonical = importlib.import_module(self.spec.name)
        if self.exports is None:
            # Former implementation names share the canonical module's state.
            sys.modules[module.__name__] = canonical
        else:
            for public, name in self.exports.items():
                setattr(module, public, getattr(canonical, name))

    def get_code(self, fullname):
        return self.spec.loader.get_code(self.spec.name)


def install():
    global _installed
    if _installed:
        return
    verify_layout()
    sys.meta_path.insert(0, LegacyFinder())
    # Existing audits import this utility. Redirect historical source hashing,
    # while retaining their exact frozen manifests and expected SHA-256 values.
    from evaluation import reference_sources

    original_sha = reference_sources.sha

    def historical_source_sha(path):
        return original_sha(current_path(path))

    reference_sources.sha = historical_source_sha
    _installed = True
