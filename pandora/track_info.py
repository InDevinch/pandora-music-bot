"""Conservative metadata-based version labels and possible-duplicate warnings."""
import re
from difflib import SequenceMatcher
from .discovery import clean_title, identity


VERSIONS={'remix':'ремікс','live':'live','slowed':'slowed','sped up':'sped up',
          'cover':'кавер','acoustic':'акустика','instrumental':'інструментал','remaster':'ремастер'}


def version_labels(title):
    bracketed=' '.join(re.findall(r'\([^)]*\)|\[[^]]*\]|\s[-–—]\s.*$',title.casefold()))
    labels=[]
    for word,label in VERSIONS.items():
        pattern=r'\b'+word+r'(?:ed)?\b'
        if re.search(pattern,bracketed) or (word in {'remix','slowed','sped up','remaster'} and re.search(pattern,title.casefold())):
            labels.append(label)
    return labels


def base_title(title,artist=''):
    title=clean_title(title,artist)
    marker='|'.join(re.escape(w) for w in VERSIONS)
    title=re.sub(r'[\[(][^\])]*(?:'+marker+r')[^\])]*[\])]', '',title,flags=re.I)
    title=re.sub(r'\s[-–—]\s[^\n]*(?:'+marker+r')[^\n]*$', '',title,flags=re.I)
    title=re.sub(r'\b(?:slowed(?:\s*(?:and|\+|&)\s*reverb)?|sped up|remix|remastered?(?:\s+\d{4})?)\b','',title,flags=re.I)
    return identity('',title)


def similar_in_library(artist,title,rows):
    base=base_title(title,artist)
    artist_key=identity('',re.sub(r'\s*(?:[-–—]\s*topic|vevo)$','',artist,flags=re.I))
    matches=[]
    for row in rows:
        other=base_title(row['title'],row['artist'])
        same_artist=SequenceMatcher(None,artist_key,identity('',row['artist'])).ratio()>=0.78
        exact=base==other and bool(base)
        if (exact and (same_artist or not artist_key)) or (same_artist and len(base)>5 and SequenceMatcher(None,base,other).ratio()>=0.93):
            matches.append(row)
            if len(matches)>=3: break
    return matches
