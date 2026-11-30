"""Portable, bounded native ZIP archives with managed images, never remote fetches."""
import hashlib
import io
import json
import re
import zipfile
from azella.studio.domain import MAX_FILE,MAX_ROWS,checked_zip,validate_item

FORMAT='azella-library-v1'


class ArchiveRows(list):
    def __init__(self,*args):super().__init__(*args);self.media_assets={};self.media_metadata={}


def read_archive(data):
    from azella.studio.media import validate
    with checked_zip(data,max_members=1001) as archive:
        names={m.filename:m for m in archive.infolist() if not m.is_dir()}
        if 'library.json' not in names:return None
        if len(names)!=len([m for m in archive.infolist() if not m.is_dir()]):raise ValueError('Duplicate archive filenames')
        if any((m.external_attr>>16)&0o170000==0o120000 for m in names.values()):raise ValueError('Archive symlinks forbidden')
        document=json.loads(archive.read(names['library.json']).decode('utf-8-sig'))
        if not isinstance(document,dict) or document.get('format')!=FORMAT:raise ValueError('Unsupported library archive')
        records=document.get('records')
        if not isinstance(records,list) or len(records)>MAX_ROWS:raise ValueError('Invalid archive record count')
        rows=ArchiveRows()
        for number,raw in enumerate(records,2):
            if not isinstance(raw,dict):raise ValueError('Archive record must be an object')
            value=dict(raw);assets=value.pop('media',[])
            if not isinstance(assets,list) or len(assets)>5:raise ValueError('At most five images per record')
            # Database IDs, sync pointers and local paths cannot establish authority.
            for field in ('id','identity','legacy_id','revision'):value.pop(field,None)
            attrs=value.get('attributes',{})
            if not isinstance(attrs,dict) or any(k.startswith('_') or k in ('local_image','image_path') for k in attrs):raise ValueError('Internal metadata is not portable')
            validate_item(value);rows.append(value)
            staged=[];metadata=[]
            for asset in assets:
                if not isinstance(asset,dict) or not isinstance(asset.get('file'),str) or not re.fullmatch(r'images/[a-f0-9]{64}\.webp',asset['file']):raise ValueError('Invalid archive image reference')
                member=names.get(asset['file'])
                if not member:raise ValueError('Missing archive image')
                content=archive.read(member)
                if hashlib.sha256(content).hexdigest()!=asset['file'][7:-5]:raise ValueError('Archive image digest mismatch')
                details={k:asset.get(k,'') for k in ('license','attribution','source_url')}
                if any(not isinstance(v,str) or len(v)>2000 or '\x00' in v for v in details.values()):raise ValueError('Invalid image attribution')
                if details['source_url'] and not details['source_url'].startswith('https://'):raise ValueError('Image source must be HTTPS')
                metadata.append(details)
                staged.append(validate('import.webp',content))
            if staged:rows.media_assets[number]=staged;rows.media_metadata[number]=metadata
        return rows


def export_archive(repo,root,user,selector,ids,*,with_images=True,include_sources=False):
    from azella.studio.library_transfers import resolve_library,read_source,source_images
    from azella import modules
    library=resolve_library(root,user,selector)
    if not isinstance(ids,list) or not 1<=len(ids)<=100 or any(type(i)is not int or i<=0 for i in ids) or len(set(ids))!=len(ids):raise ValueError('Export 1..100 selected records')
    if with_images and not modules.enabled('media',root,library.get('group_id',0)):raise PermissionError('Media module disabled')
    records=[];images={};total=0
    for ident in ids:
        row=read_source(repo,root,library,ident);payload=row['payload']
        attrs={k:v for k,v in payload.items() if not k.startswith('_') and k not in ('title','description','tags','sources','file_id','file_unique_id','local_image','image_path','image_url','images','image_ids','source_text','source_chat_id','source_topic_id','source_message_id','ingredients_source_text','normalization_version')}
        if not include_sources:
            for name in ('source','source_url','url'):attrs.pop(name,None)
        record={'kind':payload.get('_studio_kind',row['category']),'title':payload['title'],'description':payload.get('description',''),'tags':payload.get('tags',[]),'attributes':attrs,'sources':payload.get('sources',[]) if include_sources else [],'media':[]}
        image_metadata={}
        if with_images and library['kind']=='global':
            image_metadata={m['digest']:m for m in repo.query('SELECT m.digest,m.license,m.attribution,m.source_url FROM studio_media m JOIN studio_item_media im ON im.media_id=m.id WHERE im.item_id=%s',(ident,))}
        if with_images:
            for index,image in enumerate(source_images(root,library,row)):
                content=image['content'];digest=hashlib.sha256(content).hexdigest();filename='images/'+digest+'.webp'
                if filename not in images:
                    total+=len(content)
                    if total>MAX_FILE:raise ValueError('Export exceeds 12 MB; select fewer records')
                    images[filename]=content
                original=row.get('media',[])[index]['digest']
                provenance=image_metadata.get(original,image)
                record['media'].append({'file':filename,'license':provenance.get('license',''),'attribution':provenance.get('attribution',''),'source_url':provenance.get('source_url','')})
        records.append(record)
    manifest=json.dumps({'format':FORMAT,'records':records},ensure_ascii=False).encode()
    if total+len(manifest)>MAX_FILE:raise ValueError('Export exceeds 12 MB')
    output=io.BytesIO()
    with zipfile.ZipFile(output,'w',compression=zipfile.ZIP_STORED) as archive:
        archive.writestr('library.json',manifest)
        for filename,content in images.items():archive.writestr(filename,content)
    if len(output.getvalue())>MAX_FILE:raise ValueError('Export exceeds 12 MB')
    return output.getvalue()
