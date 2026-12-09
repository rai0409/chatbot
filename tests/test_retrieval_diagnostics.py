import hashlib
import json

import pytest

from tools import retrieval_diagnostics as d


def fixture():
    docs = [{"document_id":"doc","domain":"business","content":"PRIVATE_MARKER"}]
    chunks = [dict(chunk_id=i, document_id="doc") for i in ("a","b","c")]
    cases = [dict(case_id=str(i), gold_chunk_ids=gold, answerable=bool(gold), primary_category="sample")
             for i,gold in enumerate((["a","b"],["a"],["a"],[]))]
    ranks = [dict(case_id=str(i),candidate_id=m,top_chunk_ids=order)
             for m in d.MODELS for i,order in enumerate((["a","c","b"], [], ["c","a"], []))]
    return [docs,chunks,cases,ranks]


def test_partition():
    result = d.analyze(fixture(), "test")
    overall = result["metrics"]["models"][d.MODELS[0]]["overall"]
    assert result["denominators"] == {"answerable":3,"unanswerable":1}
    assert overall["macro"]["recall@1"] == pytest.approx(.5/3)
    assert overall["macro"]["precision@5"] == pytest.approx(3/15)
    for k in d.KS:
        counts = overall["counts"]
        assert sum(counts[f"{p}_at_{k}"] for p in ("miss","partial_gold_hit","all_gold_hit")) == 3
    assert counts["partial_gold_hit_at_1"] == 1 and counts["all_gold_hit_at_5"] == 2
    assert b"PRIVATE_MARKER" not in d.encode(result)
    assert result["metrics"]["paired"]["p_value"] is None


def test_zero():
    t = fixture()
    t[2] = t[2][-1:]
    t[3] = [r for r in t[3] if r["case_id"]=="3"]
    assert d.analyze(t,"x")["metrics"]["models"][d.MODELS[0]]["overall"]["macro"] is None


def test_grades():
    gold = tuple(d.Relevant(i,None,None,g) for i,g in [("a",1),("b",3)])
    ranked = [d.RankedChunk(i,"","") for i in ("a","b")]
    assert d.scores(ranked,gold)["ndcg@1"] == pytest.approx(1/7)


@pytest.mark.parametrize("change",["missing","duplicate_rank_row","unknown_chunk","duplicate_rank","duplicate_gold",
                                   "duplicate_doc","missing_parent","foreign_scope","private_mail"])
def test_violation(change):
    t=fixture()
    if change=="missing": t[3].pop()
    if change=="duplicate_rank_row": t[3].append(t[3][0])
    if change=="unknown_chunk": t[3][0]["top_chunk_ids"]=["unknown"]
    if change=="duplicate_rank": t[3][0]["top_chunk_ids"]=["a","a"]
    if change=="duplicate_gold": t[2][0]["gold_chunk_ids"]=["a","a"]
    if change=="duplicate_doc": t[0].append(t[0][0])
    if change=="missing_parent": t[1][0]["document_id"]="none"
    if change=="foreign_scope": t[0][0]["tenant_id"]="foreign"
    if change=="private_mail": t[0][0]["parser"]="mail-ingest"
    with pytest.raises((KeyError,ValueError)): d.analyze(t,"x")


@pytest.mark.parametrize("raw",['{','{"x":NaN}','1e999','{"x":1,"x":2}'])
def test_invalid_json(raw):
    with pytest.raises(ValueError): d.decode(raw)


@pytest.fixture
def invocation(tmp_path, monkeypatch):
    files=[]
    for n,rows in enumerate(fixture()):
        lines=[d.encode(row).replace(b"\n", b" ")+b"\n" for row in rows]
        raw=b"".join(lines)
        path=tmp_path/str(n)
        path.write_bytes(raw)
        files.append((path.name,hashlib.sha256(raw).hexdigest(),len(raw),max(map(len,lines)),len(rows)))
    monkeypatch.setattr(d,"FILES",files)
    path=tmp_path/"manifest"
    path.write_bytes(d.encode(d.manifest(files)))
    return ["--manifest",str(path),"--input-dir",str(tmp_path),"--output",str(tmp_path/"result.json"),"--seed","0"]


@pytest.mark.parametrize("mode",["ok","collision","manifest","data","symlink","traversal","rows","timeout"])
def test_cli(mode, invocation,tmp_path,monkeypatch):
    out=tmp_path/"result.json"
    if mode=="collision": out.write_text("original")
    if mode=="manifest": (tmp_path/"manifest").write_text("{}")
    if mode=="data": (tmp_path/"0").write_bytes(b"{}\n")
    if mode=="symlink":
        (tmp_path/"0").rename(tmp_path/"real")
        (tmp_path/"0").symlink_to(tmp_path/"real")
    if mode=="traversal": invocation[3]=str(tmp_path/".."/tmp_path.name)
    if mode=="rows": monkeypatch.setattr(d,"ROWS",2)
    if mode=="timeout": monkeypatch.setattr(d,"SECONDS",0)
    code=d.main(invocation)
    if mode=="ok":
        assert code==0
        invocation[5]=str(tmp_path/"repeat")
        assert d.main(invocation)==0 and out.read_bytes()==(tmp_path/"repeat").read_bytes()
    elif mode in ("rows","timeout"):
        assert code==3 and not out.exists()
        partial=json.loads((tmp_path/"result.partial.json").read_bytes())
        assert set(partial)=={"processed","total","remaining","reason"}
        assert partial["processed"]+partial["remaining"]==partial["total"]
    elif mode=="collision":
        assert code==2 and out.read_text()=="original"
    else:
        assert code==2 and not out.exists()
