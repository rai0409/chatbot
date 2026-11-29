"""Fixed tabular comparison registry; optional dependencies are lazy."""
import hashlib
import importlib
from importlib.metadata import version
from pathlib import Path

from . import backends
from .contracts import ContractError

MODELS = {
    'T01': ('lightgbm', 'legacy', False), 'T02': ('lightgbm', 'legacy', True),
    'T03': ('lightgbm', 'improved', True), 'T04': ('catboost', 'legacy', False),
    'T05': ('catboost', 'legacy', True), 'T06': ('catboost', 'improved', True),
    'T07': ('catboost', 'categorical', True), 'T08': ('xgboost', 'legacy', False),
    'T09': ('hgb', 'legacy', False), 'T10': ('lr', 'improved', True),
    'T11': ('tabicl', 'legacy', True), 'T12': ('tabicl', 'improved', True),
}
CHECKPOINT = 'tabicl-classifier-v2-20260212.ckpt'
REVISION = '4dcd344ece2c00be9e831fdd35bed57b5ad83e19'
SHA256 = 'bdc7dbd5e4ff21f8f0456fcf90c6b7cdf72dbea960f2d05b19bec19f9b3d4ed0'
SIZE = 110368038


class BackendFailure(RuntimeError):
    def __init__(self, status, stage):
        super().__init__(status)
        self.status = status
        self.stage = stage


def verify_checkpoint(path):
    if not path or not Path(path).is_file():
        raise BackendFailure('MODEL_UNAVAILABLE', 'checkpoint')
    p = Path(path)
    with p.open('rb') as f:
        sha = hashlib.file_digest(f, 'sha256').hexdigest()
    size = p.stat().st_size
    if sha != SHA256 or size != SIZE:
        raise BackendFailure('CHECKPOINT_MISMATCH', 'checkpoint')
    return {'repository': 'jingang/TabICL', 'revision': REVISION, 'filename': CHECKPOINT,
            'expected_sha256': SHA256, 'actual_sha256': sha, 'expected_bytes': SIZE, 'actual_bytes': size}


def make(model_id, seed, checkpoint=None):
    if model_id not in MODELS:
        raise ContractError('unknown tabular model')
    name, kind, regularized = MODELS[model_id]
    if name in backends.NAMES:
        probe = backends.probe(name)
        if probe['status'] != 'PASS':
            raise BackendFailure(probe['status'], 'import')
        if not regularized:
            estimator = backends.make(name, seed)
            return estimator, probe['version'], {'profile': 'legacy', 'parameters': _safe_parameters(estimator.get_params())}
        if name == 'lightgbm':
            from lightgbm import LGBMClassifier
            params = dict(n_estimators=300, learning_rate=.03, num_leaves=15, max_depth=4,
                          min_child_samples=10, reg_alpha=.1, reg_lambda=1., n_jobs=1, verbosity=-1, random_state=seed)
            return LGBMClassifier(**params), probe['version'], params
        from catboost import CatBoostClassifier
        params = dict(iterations=300, learning_rate=.03, depth=4, l2_leaf_reg=5., thread_count=1,
                      verbose=False, allow_writing_files=False, random_seed=seed)
        if kind == 'categorical':
            from .tabular_features import IMPROVED
            params['cat_features'] = [len(IMPROVED)]
        return CatBoostClassifier(**params), probe['version'], params
    module = 'sklearn' if name == 'lr' else 'tabicl'
    try:
        importlib.import_module(module)
    except ModuleNotFoundError as exc:
        raise BackendFailure('DEPENDENCY_UNAVAILABLE' if exc.name == module else 'FAILED', 'import') from exc
    if name == 'lr':
        from sklearn.linear_model import LogisticRegression
        from sklearn.pipeline import make_pipeline
        from sklearn.preprocessing import StandardScaler
        params = dict(C=1., max_iter=1000, random_state=seed)
        return make_pipeline(StandardScaler(), LogisticRegression(**params)), version('scikit-learn'), {'scaler': 'StandardScaler', **params}
    identity = verify_checkpoint(checkpoint)
    from tabicl import TabICLClassifier
    params = dict(model_path=str(Path(checkpoint).absolute()), checkpoint_version=CHECKPOINT,
                  allow_auto_download=False, n_estimators=8, random_state=seed, device='cpu', kv_cache=False, n_jobs=1)
    return TabICLClassifier(**dict(params, model_path=Path(params['model_path']))), version('tabicl'), {'parameters': params, 'checkpoint': identity}


def _safe_parameters(params):
    from .comparison import report_params
    # Legacy constructors contain only JSON-native settings, tuples and nonfinite floats.
    return report_params(params)


def exceptions(model_id):
    name = MODELS[model_id][0]
    return backends.exceptions(name) if name in backends.NAMES else (ValueError, RuntimeError, OSError, ImportError)
