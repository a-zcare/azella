"""Scored review hints. Transliterations and near matches never establish identity."""
import re
from difflib import SequenceMatcher
from azella.studio.domain import normalized

RU_LAT=dict(zip('абвгдеёзийклмнопрстуфыэ', ['a','b','v','g','d','e','e','z','i','i','k','l','m','n','o','p','r','s','t','u','f','y','e']))
RU_LAT.update({'ж':'zh','х':'kh','ц':'ts','ч':'ch','ш':'sh','щ':'shch','ю':'yu','я':'ya','ь':'','ъ':''})


def title(value):return normalized(re.sub(r'\s*[\[(](?:18|19|20|21)\d{2}[\])]\s*$','',value))


def translit(value):return ''.join(RU_LAT.get(c,c) for c in title(value))


def candidates(item,rows):
    kind=item['kind'];attrs=item.get('attributes',{});name=title(item['title']);found=[]
    aliases={title(str(v)) for v in [item['title'],attrs.get('original_title',''),*attrs.get('alternative_titles',[])] if v}
    for other in rows:
        if other.get('id')==item.get('id') or other['kind']!=kind:continue
        theirs=other.get('attributes',{});other_name=title(other['title']);reasons=[];score=0
        same_year=bool(attrs.get('year') and str(attrs['year'])==str(theirs.get('year')))
        conflict=bool(attrs.get('year') and theirs.get('year') and not same_year)
        same_author=bool(normalized(attrs.get('author','')) and normalized(attrs.get('author',''))==normalized(theirs.get('author','')))
        isbn=lambda value:re.sub(r'[^0-9X]','',str(value).upper())
        if kind=='book' and isbn(attrs.get('isbn','')) and isbn(attrs.get('isbn',''))==isbn(theirs.get('isbn','')):reasons.append('same_isbn');score=1
        if name==other_name and kind not in ('movie','series','anime','book','recipe'):
            reasons.append('same_title_review');score=max(score,.75)
        external=attrs.get('external_id')
        if external and external==theirs.get('external_id'):reasons.append('same_external_id');score=1
        if kind in ('movie','series','anime') and same_year and name==other_name:reasons.append('same_title_year');score=max(score,.98)
        if kind=='book' and same_author:
            if name==other_name:reasons.append('same_title_author');score=max(score,.98)
            elif min(len(name),len(other_name))>=6 and (name.startswith(other_name+' ') or other_name.startswith(name+' ') or name.startswith(other_name+':') or other_name.startswith(name+':')):reasons.append('title_variant_same_author');score=max(score,.8)
        other_aliases={title(str(v)) for v in [other['title'],theirs.get('original_title',''),*theirs.get('alternative_titles',[])] if v}
        if kind!='recipe' and not conflict and aliases&other_aliases and (same_year or same_author):reasons.append('alternative_title');score=max(score,.9)
        if kind in ('movie','series','anime') and same_year and name!=other_name and translit(name)==translit(other_name):reasons.append('translated_spelling_hint');score=max(score,.78)
        if kind!='recipe' and not conflict and (same_year or same_author) and min(len(name),len(other_name))>=8 and SequenceMatcher(None,name,other_name).ratio()>=.88:reasons.append('similar_title');score=max(score,.72)
        a=normalized(item.get('description',''));b=normalized(other.get('description',''))
        if kind!='recipe' and not conflict and min(len(a),len(b))>=120 and SequenceMatcher(None,a[:2000],b[:2000]).ratio()>=.93:reasons.append('near_description');score=max(score,.65)
        if kind=='recipe' and name==other_name and attrs.get('ingredients') and attrs.get('steps') and attrs.get('ingredients')==theirs.get('ingredients') and attrs.get('steps')==theirs.get('steps'):reasons.append('same_recipe_content');score=max(score,.95)
        if reasons:found.append(dict(id=other.get('id'),title=other['title'],reason=reasons[0],reasons=reasons,score=score,requires_review=True,automatic=False))
    return sorted(found,key=lambda r:(-r['score'],r.get('id') or 0))[:20]
