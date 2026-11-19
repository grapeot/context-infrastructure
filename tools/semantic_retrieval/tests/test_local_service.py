import pytest
from tools.semantic_retrieval.local_server import validate_request


def test_endpoint_accepts_only_named_model_and_bounded_text():
    assert validate_request({'model': 'BAAI/bge-m3', 'input': '合成文本'}, 'BAAI/bge-m3') == (['合成文本'], 'float')
    for payload in [
        {'model': 'other', 'input': 'text'},
        {'model': 'BAAI/bge-m3', 'input': [[1, 2]]},
        {'model': 'BAAI/bge-m3', 'input': ['x'] * 33},
        {'model': 'BAAI/bge-m3', 'input': 'x' * 32001},
        {'model': 'BAAI/bge-m3', 'input': 'x', 'encoding_format': 'invalid'},
    ]:
        with pytest.raises(ValueError):
            validate_request(payload, 'BAAI/bge-m3')


def test_model_identity_rejects_tampered_files(tmp_path):
    import hashlib,json
    from tools.semantic_retrieval.local_server import verify_model, MODEL_ID
    folder=tmp_path/'models'/MODEL_ID.split('@')[1];folder.mkdir(parents=True)
    names=['pytorch_model.bin','config.json','tokenizer.json','modules.json','1_Pooling/config.json']
    hashes={}
    for name in names:
        path=folder/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'synthetic')
        hashes[name]=hashlib.sha256(path.read_bytes()).hexdigest()
    receipt={'repository':'BAAI/bge-m3','revision':MODEL_ID.split('@')[1],'path':str(folder),'files':hashes}
    (tmp_path/'model-install.json').write_text(json.dumps(receipt))
    assert verify_model(folder)==folder
    (folder/'config.json').write_text('tampered')
    with pytest.raises(ValueError,match='checksum mismatch'):
        verify_model(folder)
