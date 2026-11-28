"""CPU model adapters with explicit class and dependency contracts."""
import importlib
from .contracts import ContractError

NAMES = ('lightgbm', 'catboost', 'xgboost', 'hgb')


def available(name):
    if name not in NAMES:
        raise ContractError('unknown backend')
    module = {'lightgbm': 'lightgbm', 'catboost': 'catboost', 'xgboost': 'xgboost', 'hgb': 'sklearn'}[name]
    try:
        return importlib.import_module(module).__version__
    except ImportError:
        return None


def make(name, seed=42):
    if name not in NAMES:
        raise ContractError('unknown backend')
    if available(name) is None:
        raise ContractError('backend dependency unavailable')
    if name == 'lightgbm':
        from lightgbm import LGBMClassifier
        return LGBMClassifier(n_estimators=100, random_state=seed, n_jobs=1, verbosity=-1)
    if name == 'catboost':
        from catboost import CatBoostClassifier
        return CatBoostClassifier(iterations=100, random_seed=seed, thread_count=1, verbose=False, allow_writing_files=False)
    if name == 'xgboost':
        from xgboost import XGBClassifier
        return XGBClassifier(n_estimators=100, random_state=seed, n_jobs=1, tree_method='hist')
    from sklearn.ensemble import HistGradientBoostingClassifier
    return HistGradientBoostingClassifier(max_iter=100, random_state=seed)


def exceptions(name):
    """Backend-specific exceptions plus ordinary estimator failures."""
    common = (ValueError, RuntimeError, OSError, ImportError)
    if name == 'catboost':
        from catboost import CatBoostError
        return common + (CatBoostError,)
    if name == 'lightgbm':
        from lightgbm.basic import LightGBMError
        return common + (LightGBMError,)
    if name == 'xgboost':
        from xgboost.core import XGBoostError
        return common + (XGBoostError,)
    if name == 'hgb': return common
    raise ContractError('unknown backend')
