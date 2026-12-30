from app.services import tenant_export as export


def test_tenant_export_exact_review():
    row = {"id":"1","text":"demonstration"}
    proof = {"approved_sha256":export.digest(export.encode(row))}
    assert export.approved(row,proof)
    assert not export.approved(dict(row,text="changed"),proof)
    assert not export.approved(dict(row,id="2"),proof)
    assert not export.approved(row,None)


def test_tenant_export_no_credential_columns():
    for _, projection in export.DATASETS.values():
        assert "*" not in projection
        for forbidden in ("password","access_token","secret","avatar_url","variables_json","metadata_json"):
            assert forbidden not in projection.lower()
