"""Unicode-aware cached local search. No network or SQLite NOCASE assumptions."""
import json
import re
import unicodedata

FIELDS=('title','original_title','alternative_titles','author_aliases','description','genres','tags','country','city','type','author','location_text','ingredients_text','meal')


def fold(value):
    if isinstance(value,(list,tuple)): value=' '.join(map(str,value))
    text=unicodedata.normalize('NFKD',str(value or '').casefold().replace('ё','е'))
    result=[];latin=False
    for char in text:
        if unicodedata.combining(char):
            if not latin: result.append(char)
        else:
            latin='LATIN' in unicodedata.name(char,'')
            result.append(char)
    return ' '.join(unicodedata.normalize('NFC',''.join(result)).split())


def words(value): return re.findall(r'[^\W_]+',fold(value),re.UNICODE)


def distance_one(a,b,maximum=1):
    if max(len(a),len(b))>64: return False
    if abs(len(a)-len(b))>maximum: return False
    previous=list(range(len(b)+1))
    before_previous=None
    for i,ca in enumerate(a,1):
        current=[i]
        for j,cb in enumerate(b,1):
            cost=min(current[-1]+1,previous[j]+1,previous[j-1]+(ca!=cb))
            if i>1 and j>1 and ca==b[j-2] and a[i-2]==cb:
                cost=min(cost,before_previous[j-2]+1)
            current.append(cost)
        if min(current)>maximum: return False
        before_previous,previous=previous,current
    return previous[-1]<=maximum


class SearchIndex:
    def __init__(self,rows):
        self.entries=[]
        for row in rows:
            row=dict(row)
            data=json.loads(row['payload']) if isinstance(row['payload'],str) else row['payload']
            if not isinstance(data,dict) or data.get('_studio_archived') is True:continue
            fields={key:fold(data.get(key,'') if key!='title' else row['title'])[:16384] for key in FIELDS}
            combined=' '.join(fields.values())
            self.entries.append((row,data,fields,combined,set(words(combined))))

    def find(self,query='',*,categories=None,filters=None,limit=20,offset=0,max_limit=1000):
        if type(max_limit) is not int or not 1<=max_limit<=10000:
            raise ValueError('Invalid search result bound')
        limit=max(0,min(int(limit),max_limit));offset=max(0,int(offset))
        if not limit: return []
        normalized=fold(query[:256]);terms=words(query[:256]);filters=filters or {};matches=[];seen=set()
        for row,data,fields,combined,tokens in self.entries:
            if categories and row['category'] not in categories: continue
            if any(filters.get(key) and fold(filters[key]) not in fields.get(key,'') for key in ('country','city','genres','type')): continue
            if filters.get('year') and str(filters['year']) not in str(data.get('year','')): continue
            image=any(data.get(k) for k in ('file_id','local_image','image_url'))
            if filters.get('photo') is True and not image: continue
            if filters.get('photo') is False and image: continue
            title=fields['title']
            if not terms: score=0
            elif title==normalized: score=1000
            elif title.startswith(normalized): score=800
            elif normalized in title: score=600
            elif all(term in title for term in terms): score=550
            elif all(term in combined for term in terms): score=300
            elif all(term in combined or (len(term)>=4 and any(distance_one(term,t,1 if len(term)<9 else 2) for t in tokens if abs(len(t)-len(term))<=2)) for term in terms): score=100
            else: continue
            identity=('id',row['id'])  # Retained copies remain visible even with a shared provider ID.
            matches.append((score,title,row,identity))
        matches.sort(key=lambda v:(-v[0],v[1],v[2]['id']))
        unique=[]
        for score,_,row,identity in matches:
            if identity not in seen:
                seen.add(identity)
                unique.append(dict(row,relevance=score))
        return unique[max(0,offset):max(0,offset)+max(0,limit)]
