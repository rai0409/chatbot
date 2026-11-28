from eval.mail_preprocess import dataset, pilot_dataset, pilot_validation, splits


def test_pilot_reproducible_and_labels():
    data,prov,dup=pilot_dataset.generate(42)
    data2,prov2,dup2=pilot_dataset.generate(42)
    assert (data,prov,dup)==(data2,prov2,dup2)
    quality,m=pilot_validation.audit(data,prov,dup,42)
    assert len(data['records'])==400 and quality['scenario_families']>=100
    assert set(quality['domains'].values())=={15}
    assert set(quality['difficulties'].values())=={10}
    assert set(quality['structures'])=={'CONTENT','HEADER','SIGNATURE','LEGAL_FOOTER','SOCIAL','SEPARATOR','OTHER'}
    assert set(quality['retention'])=={'KEEP','EXCLUDE','UNKNOWN'}
    for r in data['records']:
        assert ''.join(r['text'][s['start']:s['end']] for s in r['spans'])==r['text']
        assert all(s['retention']=='KEEP' for s in r['spans'] if s['importance']=='CRITICAL')
    assert sum(x['mails'] for x in m['statistics'].values())==400
    splits.verify(data,m);dataset.validate(data)


def test_near_duplicates_transitive_and_family():
    base='業務内容を確認して担当部署へ詳しい連絡をお願いします。'*5
    records=[{'mail_id':'a','text':base},{'mail_id':'b','text':base+'追加'},{'mail_id':'c','text':base+'追記'},{'mail_id':'d','text':'別の独立した文'}]
    ids,pairs=pilot_dataset.duplicate_groups(records,['1','2','3','1'])
    assert ids['a']==ids['b']==ids['c']==ids['d']
    assert pairs


def test_slice_metrics_from_keep_all():
    from eval.mail_preprocess import baselines
    d,p,dups=pilot_dataset.generate(42); _,m=pilot_validation.audit(d,p,dups,42)
    pred=baselines.predict(d,m,'KEEP_ALL'); result=pilot_validation.slice_metrics(d,p,m,pred,'dev')
    assert result and sum(x['mails'] for x in result.values())==len(m['partitions']['dev']['mail_ids'])
    assert all(x['body_excluded']==0 and x['critical_excluded']==0 for x in result.values())
