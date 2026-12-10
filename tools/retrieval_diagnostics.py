"""Offline chunk-evidence coverage for the frozen synthetic development rankings."""
import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
import hashlib
import json
import math
import mmap
import os
from pathlib import Path
import resource
import signal
import stat
import subprocess
import tempfile
import time

from eval.bench.dataset import EvalQuery, Relevant
from eval.bench.metrics import RankedChunk, credit_by_rank, query_metrics
from rag_core.mail_access import is_private_mail_record

BASE = "50392ecf307049ec8e4b44cb4710646ee545612f"
SOURCE = "88c41f825b38f28ea8d53e23703023473b7cc226"
# path, SHA-256, bytes, longest line including newline, records
FILES = (
    ("source/documents.jsonl", "5d920b490289bd76f2683cc5b84e17d035343ff17c30f10e5c1aa6f5a871f7d1", 3363460, 7702, 480),
    ("source/chunks.jsonl", "725fc99add1c73e4aee90438b389204671bfd43c24bd2133f43aea14881be467", 6845680, 768, 9600),
    ("candidates/cases.jsonl", "2d7ef396b02217dce9a40855cf63e54ae9701779d0cec988b770b5b13805911d", 441550, 1482, 400),
    ("embedding_comparison/v1/rankings.jsonl", "d474f55f90c82d108b770789823b1258873e1a9c40c2b8d95884aa1d27867256", 448000, 577, 800),
)
MODELS = ("bge_m3_dense", "paraphrase_multilingual_minilm_l12_v2_baseline")
KS = (1, 5, 10, 20)
SECONDS, ROWS, MIB = 60, 20000, 1024


class Limit(Exception):
    pass


def require(condition):
    if not condition:
        raise ValueError("input contract violation")


def manifest(files):
    return dict(dataset="commercial_retrieval_dev_v1", scope="DEV_ACTIVE_CONTROLLED_SYNTHETIC",
                source_commit=SOURCE, files={p: h for p, h, *_ in files})


@contextmanager
def directory(path):
    path = Path(path)
    require(".." not in path.parts)
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(path.anchor or ".", flags)
    try:
        for part in path.parts[bool(path.anchor):]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def bounded_file(path, maximum):
    require(".." not in path.parts)
    with directory(path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_size <= maximum)
        yield stream


def decode(raw):
    def pairs(items):
        result = dict(items)
        require(len(result) == len(items))
        return result

    def finite(s):
        v = float(s)
        require(math.isfinite(v))
        return v
    return json.loads(raw, object_pairs_hook=pairs, parse_float=finite, parse_constant=finite)


def load(manifest_path, root, files, progress):
    with bounded_file(manifest_path, 8192) as stream:
        require(decode(stream.read(8193)) == manifest(files))
    tables = []
    processed = 0
    for path, expected, size, line_size, count in files:
        lines = []
        digest = hashlib.sha256()
        with bounded_file(root / path, size) as stream:
            while line := stream.readline(line_size + 1):
                require(len(line) <= line_size)
                if processed >= ROWS:
                    raise Limit("row_limit")
                require(len(lines) < count)
                digest.update(line)
                lines.append(line)
                processed += 1
                progress[:8] = processed.to_bytes(8, "big")
        require(len(lines) == count and digest.hexdigest() == expected)
        tables.append([decode(line) for line in lines])
    return tables


def indexed(rows, key):
    result = {r[key]: r for r in rows}
    require(len(result) == len(rows) and all(isinstance(i, str) and i for i in result))
    return result


def scores(ranked, relevant):
    query = EvalQuery("", "", "dev", "", True, relevant, (), "")
    out = query_metrics(ranked, query, "chunk", KS)
    del out["first_relevant_rank"]
    credits = credit_by_rank(ranked, relevant, "chunk")
    for k in KS:
        found = sum(new for _, new in credits[:k])
        out.update({f"precision@{k}": found / k, f"all_gold_hit_at_{k}": int(found == len(relevant)),
                    f"miss_at_{k}": int(found == 0), f"partial_gold_hit_at_{k}": int(0 < found < len(relevant))})
    return out


def summarize(rows):
    totals = Counter()
    for row in rows:
        totals.update(row)
    return dict(n=len(rows), macro={k: v / len(rows) for k, v in totals.items()} if rows else None,
                counts={k: int(v) for k, v in totals.items() if k.startswith(("all_gold", "miss_", "partial_", "hit@"))},
                reason=None if rows else "no_eligible_questions")


def analyze(tables, commit):
    documents, chunks, cases, rankings = tables
    for table in tables:
        for row in table:
            require(not any(k in row for k in ("tenant_id", "acl", "scope")))
            require(not is_private_mail_record(row, row.get("chunk_id")) and
                    not is_private_mail_record({"doc_type": row.get("document_type"), "doc_id": row.get("document_id")}))
    docs = indexed(documents, "document_id")
    parents = {k: docs[v["document_id"]] for k, v in indexed(chunks, "chunk_id").items()}
    questions = indexed(cases, "case_id")
    by_question = {m: {} for m in MODELS}
    slices = {m: defaultdict(list) for m in MODELS}
    seen = set()
    for row in rankings:
        model, qid = row["candidate_id"], row["case_id"]
        key = model, qid
        require(model in MODELS and key not in seen)
        seen.add(key)
        q = questions[qid]
        gold, order = q["gold_chunk_ids"], row["top_chunk_ids"]
        for ids in (gold, order):
            require(isinstance(ids, list) and len(set(ids)) == len(ids) and all(i in parents for i in ids))
        require(isinstance(q["answerable"], bool) and bool(gold) == q["answerable"] and len(order) <= 20)
        if not gold:
            continue
        relevant = tuple(Relevant(i, None, None, 1) for i in gold)
        metrics = scores([RankedChunk(i, "", "") for i in order], relevant)
        by_question[model][qid] = metrics
        labels = {"primary_category": q["primary_category"], "gold_count": "single" if len(gold) == 1 else "multiple"}
        for field in ("domain", "document_type", "version_status", "source_version_where_applicable"):
            values = {parents[i].get(field) for i in gold}
            labels[field] = (next(iter(values)) or "missing") if len(values) == 1 else "mixed"
        for field, value in labels.items():
            slices[model][field, value].append(metrics)
    require(len(seen) == len(questions) * len(MODELS))
    models = {}
    for m in MODELS:
        groups = defaultdict(dict)
        for (field, value), rows in slices[m].items():
            groups[field][value] = summarize(rows)
        models[m] = dict(overall=summarize(by_question[m].values()), slices=groups)
    a, b = (by_question[m] for m in MODELS)
    pairs = {}
    for k in KS:
        cells = Counter(dict.fromkeys(["both", "bge_only", "minilm_only", "neither"], 0))
        for qid in a:
            outcomes = {(True, True): "both", (True, False): "bge_only",
                        (False, True): "minilm_only", (False, False): "neither"}
            cells[outcomes[bool(a[qid][f"hit@{k}"]), bool(b[qid][f"hit@{k}"])]] += 1
        pairs[k] = cells
    diff = {key: sum(a[q][key]-b[q][key] for q in a)/len(a) for key in next(iter(a.values()), {})}
    missing = dict(file_format="absent", index_generation="absent", acl="absent", group="independence_unverified",
                   ce="no_pre_post_ranks", answer="no_answer_decisions", precision="matches_frozen_gold_only")
    return dict(schema_version=1, provenance=dict(**manifest(FILES), base=BASE, implementation_commit=commit, seed=0,
                models=MODELS, match="chunk_id", grade="binary 1: frozen gold IDs have no grades"),
                limits=dict(seconds=SECONDS, address_space_mib=MIB, rows=ROWS,
                            file_bounds={p:dict(bytes=s,line_bytes=l) for p,_,s,l,_ in FILES}),
                coverage=dict(documents=len(docs), chunks=len(parents), cases=len(cases), rankings=len(seen)),
                denominators=dict(answerable=len(a), unanswerable=len(cases)-len(a)), missing_reasons=missing,
                by_stage=dict(exact_dense=list(MODELS), cross_encoder=None, answer_decision=None),
                metrics=dict(models=models, paired=dict(hit_counts=pairs, bge_minus_minilm=diff or None,
                            ci=None, p_value=None, reason="independent_groups_unverified")), errors=[])


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)+"\n").encode()


def execute(args):
    output = args.output
    require(args.seed == 0 and output.name not in ("", ".."))
    with directory(output.parent) as parent:
        info = os.fstat(parent)
        require(info.st_uid == os.getuid() and not info.st_mode & 0o077)
        # The proc fd anchors staging and publication in this exact directory.
        anchored = Path("/proc/self/fd") / str(parent)
        partial = output.stem + ".partial.json"
        for name in (output.name, partial):
            require(not os.path.lexists(anchored / name))
        with tempfile.NamedTemporaryFile(dir=anchored) as staging, mmap.mmap(-1, 8) as progress:
            start = time.monotonic()
            pid = os.fork()
            if pid == 0:
                try:
                    _, hard = resource.getrlimit(resource.RLIMIT_AS)
                    cap = MIB * 1024**2
                    resource.setrlimit(resource.RLIMIT_AS, (min(cap, hard) if hard >= 0 else cap, hard))
                    tables = load(args.manifest, args.input_dir, FILES, progress)
                    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parents[1]).decode().strip()
                    staging.write(encode(analyze(tables, commit)))
                    staging.flush()
                    os._exit(0)
                except Limit:
                    os._exit(3)
                except MemoryError:
                    os._exit(4)
                except BaseException:  # noqa: BLE001 - Report any child failure without publishing output.
                    os._exit(2)
            reason = None
            while True:
                done, status = os.waitpid(pid, os.WNOHANG)
                if done:
                    if time.monotonic() - start >= SECONDS:
                        reason = "time_limit"
                    break
                if time.monotonic() - start >= SECONDS:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
                    reason = "time_limit"
                    break
                time.sleep(.01)
            code = 3 if reason else os.waitstatus_to_exitcode(status)
            if code in (3, 4):
                processed = int.from_bytes(progress[:8], "big")
                total = sum(row[-1] for row in FILES)
                staging.seek(0)
                staging.truncate()
                staging.write(encode(dict(processed=processed,total=total,remaining=total-processed,
                                          reason=reason or ("row_limit" if code == 3 else "memory_limit"))))
                staging.flush()
                os.link(staging.name, partial, dst_dir_fd=parent)
                return 3
            if code != 0:
                return 2
            os.link(staging.name, output.name, dst_dir_fd=parent)
            return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("manifest", "input-dir", "output"):
        parser.add_argument("--"+flag, type=Path, required=True)
    parser.add_argument("--seed", type=int, required=True, choices=[0])
    try:
        return execute(parser.parse_args(argv))
    except (OSError, ValueError):
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
