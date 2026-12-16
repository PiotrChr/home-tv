import json
from pathlib import Path

import pytest

from hometv.publication_copy import operate


def paths(tmp_path):
    ssd=tmp_path/'ssd';hdd=tmp_path/'hdd'
    for p,label in [(ssd,'ssd-id'),(hdd,'hdd-id')]:
        p.mkdir();(p/'.home-tv-volume').write_text(label);(p/'.remote-processing').mkdir()
    stage='a'*40
    root=ssd/'.remote-processing'/stage;root.mkdir()
    (root/'package.json').write_text(json.dumps({'version':'v0123456789abcdef'}))
    (root/'video').mkdir();(root/'video/segment.m4s').write_bytes(b'video'*1000)
    request={'operation':'copy','staging_id':stage,'ssd_volume_id':'ssd-id','hdd_volume_id':'hdd-id'}
    return ssd,hdd,root,request


def test_native_copy_is_complete_atomic_reusable_and_cleanup_is_scoped(tmp_path):
    ssd,hdd,root,request=paths(tmp_path)
    assert operate(request,ssd,hdd)=={'copied':True,'reused':False}
    target=hdd/'.remote-processing'/request['staging_id']
    assert (target/'video/segment.m4s').read_bytes()==(root/'video/segment.m4s').read_bytes()
    assert operate(request,ssd,hdd)['reused']
    neighbour=ssd/'.remote-processing'/('b'*40);neighbour.mkdir()
    assert operate({**request,'operation':'cleanup'},ssd,hdd)['cleaned']
    assert not root.exists() and neighbour.exists() and target.exists()


def test_native_restart_discards_only_same_lease_partial_and_flushes(tmp_path,monkeypatch):
    import hometv.publication_copy as module
    ssd,hdd,root,request=paths(tmp_path)
    stale=hdd/'.remote-processing'/('.copying-'+request['staging_id']+'-partial')
    stale.mkdir();(stale/'partial').write_bytes(b'incomplete')
    neighbour=hdd/'.remote-processing'/('.copying-'+('b'*40)+'-partial')
    neighbour.mkdir()
    flushed=[]
    monkeypatch.setattr(module,'sync_volume',lambda p:flushed.append(p))
    assert operate(request,ssd,hdd)['copied']
    assert not stale.exists() and neighbour.exists()
    assert flushed==[hdd]


def test_native_copy_rejects_links_and_removes_only_its_partial_copy(tmp_path):
    ssd,hdd,root,request=paths(tmp_path)
    outside=tmp_path/'secret';outside.write_bytes(b'private')
    (root/'escape').symlink_to(outside)
    with pytest.raises(OSError):
        operate(request,ssd,hdd)
    assert not list((hdd/'.remote-processing').iterdir())
    assert root.exists() and outside.read_bytes()==b'private'


@pytest.mark.parametrize('change',[{'staging_id':'../escape'},{'ssd_volume_id':'wrong'},{'hdd_volume_id':'wrong'},{'operation':'shell'}])
def test_native_helper_accepts_only_bounded_identified_operations(tmp_path,change):
    ssd,hdd,root,request=paths(tmp_path)
    with pytest.raises(ValueError):
        operate({**request,**change},ssd,hdd)
    assert root.exists()
