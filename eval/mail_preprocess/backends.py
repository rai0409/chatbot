"""CPU model adapters with explicit class and dependency contracts."""
import importlib
import sys
from .contracts import ContractError

NAMES = ('lightgbm', 'catboost', 'xgboost', 'hgb')


def probe(name):
    if name not in NAMES:
        raise ContractError('unknown backend')
    if name == 'lightgbm':
        # Retain historical model names in comparison reports, even on a host with the package.
        return {'status': 'DEPENDENCY_UNAVAILABLE', 'stage': 'import', 'exception_type': 'RetiredBackend'}
    module = {'catboost': 'catboost', 'xgboost': 'xgboost', 'hgb': 'sklearn'}[name]
    try:
        return {'status': 'PASS', 'version': importlib.import_module(module).__version__}
    except ModuleNotFoundError as exc:
        return {'status': 'DEPENDENCY_UNAVAILABLE' if exc.name == module else 'FAILED', 'stage': 'import', 'exception_type': type(exc).__name__}
    except (ImportError, OSError) as exc:
        return {'status': 'FAILED', 'stage': 'import', 'exception_type': type(exc).__name__}
    except ContractError:
        raise
    except exceptions(name) as exc:
        return {'status': 'FAILED', 'stage': 'import', 'exception_type': type(exc).__name__}


def available(name):
    return probe(name).get('version')


def make(name, seed=42):
    if name not in NAMES:
        raise ContractError('unknown backend')
    if available(name) is None:
        raise ContractError('backend dependency unavailable')
    if name == 'lightgbm':
        raise ContractError('retired backend')
    if name == 'catboost':
        from catboost import CatBoostClassifier
        return CatBoostClassifier(iterations=100, random_seed=seed, thread_count=1, verbose=False, allow_writing_files=False)
    if name == 'xgboost':
        from xgboost import XGBClassifier
        return XGBClassifier(n_estimators=100, random_state=seed, n_jobs=1, tree_method='hist')
    from sklearn.ensemble import HistGradientBoostingClassifier
    return HistGradientBoostingClassifier(max_iter=100, random_state=seed)


def exceptions(name):
    """Known exceptions without importing a failed backend in an exception handler."""
    if name not in NAMES: raise ContractError('unknown backend')
    common = (ValueError, RuntimeError, OSError, ImportError)
    module, attribute = {'catboost': ('catboost', 'CatBoostError'), 'lightgbm': ('lightgbm.basic', 'LightGBMError'), 'xgboost': ('xgboost.core', 'XGBoostError'), 'hgb': (None, None)}[name]
    cls = getattr(sys.modules.get(module), attribute, None) if module else None
    return common + ((cls,) if isinstance(cls, type) and issubclass(cls, Exception) else ())
