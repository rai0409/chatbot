"""Prepare mail datasets and evaluate synthetic data on train folds and dev."""
import argparse
import sys
from pathlib import Path
from . import baselines, comparison, dataset, feature_runner, metrics, splits
from .contracts import ContractError, read_json, write_json

def main():
    parser = argparse.ArgumentParser()
    subs = parser.add_subparsers(dest='command', required=True)
    for name in ('validate', 'split', 'baseline', 'score', 'features', 'compare'):
        p = subs.add_parser(name)
        p.add_argument('--dataset', required=True)
        if name in ('baseline', 'score', 'features', 'compare'): p.add_argument('--splits', required=True)
        if name == 'compare':
            p.add_argument('--seed', type=int, required=True)
            p.add_argument('--backends', nargs='+')
            p.add_argument('--ruri-model')
            p.add_argument('--ruri-device', choices=['cpu'], default='cpu')
        if name == 'features': p.add_argument('--mode', choices=('dev', 'oof'), required=True)
        if name == 'score': p.add_argument('--predictions', required=True)
        if name == 'split': p.add_argument('--seed', type=int, required=True)
        if name != 'validate': p.add_argument('--out', required=True)
    args = parser.parse_args()
    try:
        data = dataset.load(args.dataset)
        if args.command == 'validate':
            import json
            print(json.dumps(dataset.validate(data), ensure_ascii=False, sort_keys=True))
        elif args.command == 'split':
            write_json(args.out, splits.make(data, args.seed))
        else:
            dataset.require_synthetic_evaluation(data)
            manifest = read_json(args.splits)
            splits.verify(data, manifest)
            if args.command == 'compare':
                report = comparison.run(data, manifest, args.out, args.seed, args.backends, args.ruri_model, args.ruri_device)
                if report['overall_status'] != 'PASS': return 1
            elif args.command == 'features':
                feature_runner.generate(data, manifest, args.mode, args.out)
            elif args.command == 'score':
                write_json(args.out, metrics.evaluate(data, manifest, read_json(args.predictions)))
            else:
                out = Path(args.out)
                out.mkdir(exist_ok=False)
                reports = {}
                for model in ('KEEP_ALL', 'CONSERVATIVE_SEPARATOR'):
                    pred = baselines.predict(data, manifest, model)
                    write_json(out / (model.lower() + '-predictions.json'), pred)
                    reports[model] = metrics.evaluate(data, manifest, pred)
                write_json(out / 'baseline-report.json', reports)
    except (ContractError, OSError, ValueError, TypeError) as exc:
        print('error: ' + str(exc), file=sys.stderr)
        return 1
    return 0

if __name__ == '__main__':
    sys.exit(main())
