"""Pin actual local model/tokenizer bytes; never infer identity from dimension."""
from functools import lru_cache
import hashlib
import json
from pathlib import Path


@lru_cache(maxsize=8)
def _files_identity(name, signatures):
    records=[]
    for text, size, stamp in signatures:
        path=Path(text)
        before=path.stat()
        if (before.st_size,before.st_mtime_ns)!=(size,stamp):
            raise ValueError('embedding artifacts changed during identity read')
        digest=hashlib.sha256()
        with path.open('rb') as handle:
            for block in iter(lambda:handle.read(1024*1024),b''):digest.update(block)
        after=path.stat()
        if (after.st_size,after.st_mtime_ns)!=(size,stamp):
            raise ValueError('embedding artifacts changed during identity read')
        records.append([path.name,digest.hexdigest()])
    payload=json.dumps({'model':name,'files':records,'metric':'cosine','index_version':1},sort_keys=True,separators=(',',':'))
    return name+'@sha256:'+hashlib.sha256(payload.encode()).hexdigest()


def identity(model):
    declared=getattr(model,'sulde_model_id',None)
    if declared is not None:
        if not isinstance(declared,str) or not declared.strip() or len(declared)>512:
            raise ValueError('invalid embedding identity')
        return declared
    inner=getattr(model,'model',None)
    directory=getattr(inner,'_model_dir',None)
    description=getattr(inner,'model_description',None)
    model_name=getattr(model,'model_name',getattr(inner,'model_name',None))
    if not directory or not description or not model_name:
        return 'unknown'
    root=Path(directory)
    selected=[root/description.model_file]
    selected.extend(sorted(path for path in root.glob('*') if path.suffix in {'.json','.txt','.model'}))
    signatures=[]
    for path in selected:
        stat=path.stat()
        signatures.append((str(path.resolve()),stat.st_size,stat.st_mtime_ns))
    return _files_identity(str(model_name),tuple(signatures))
