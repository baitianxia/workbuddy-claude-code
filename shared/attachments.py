_A41_END=r'(?:\r\n|[\s\u200b\ufeff])?'
_A41_MARKER=re.compile(r'<(image_local_path|attachment)>([^<>\n]+)</\1>'+_A41_END+
    r'|(?<![\w@])@//(?!\s)([^/<>\r\n]+)/((?:#L|:)\d+(?:-L?\d+)?)?(?=\s|$|[，。！？、；\u200b\ufeff])'+_A41_END)

def _a41_segments(text):
    # Only balanced Markdown quotes make transport markers literal. Keep an
    # unclosed quote from hiding a real file chip or image path.
    start=0
    fence=inline=None
    for m in re.finditer(r'(?m)^ {0,3}(\x60{3,}|~{3,})(.*)$|\x60+|\n',text):
        if fence:
            if not m[1] or not m[1].startswith(fence[1]) or m[2].strip():continue
            opening,fence=fence,None
        elif m[1]:
            fence,inline=m,None
            continue
        elif m[0]=='\n':
            inline=None
            continue
        elif not inline:
            inline=m
            continue
        elif inline[0]==m[0]:
            opening,inline=inline,None
        else:continue
        yield text[start:opening.start()],text[opening.start():m.end()]
        start=m.end()
    yield text[start:],''

def _a41_mentions(msg):
    """Hand WorkBuddy's file chips to Claude Code as its own @ references.

    Claude Code reads the files itself, under its own rules. Examples inside
    Markdown code stay as they are.
    """
    if '@//' not in msg and '<' not in msg:return msg
    chips={}
    def ref(m):
        if m[1]:path=m[2]
        else:path=m[3]+re.sub(r'^:','#L',m[4] or '').replace('-L','-')
        if m[1]=='image_local_path':
            # The same picture can also appear as a numbered chip. Drop it once.
            label='@image#'+str(len(chips)+1)+':'+re.split(r'[\\/]',path)[-1]
            chips[label]=re.compile(r'(?<!\S)'+re.escape(label)+r'(?=\s|$|[\u200b\ufeff])'+_A41_END)
        return '\x00@"'+path+'" '
    def leading():
        if m:=_A41_MARKER.match(msg):return ref(m),m.end()
        for label,chip in chips.items():
            if chip and (m:=chip.match(msg)):
                chips[label]=None
                return '',m.end()
    # References in front of the text must not hide a code fence that starts it.
    lead=''
    while found:=leading():lead,msg=lead+found[0],msg[found[1]:]
    if lead and re.match(' {0,3}(?:\x60{3}|~{3})',msg):lead=lead[:-1]+'\n'
    parts=[[_A41_MARKER.sub(ref,part),literal] for part,literal in _a41_segments(msg)]
    for chip in filter(None,chips.values()):
        for row in parts:
            row[0],count=chip.subn('',row[0],count=1)
            if count:break
    out=lead+''.join(part+literal for part,literal in parts)
    # The CLI only recognizes a reference at the start of a word.
    return re.sub(r'(^|\s)?\x00',lambda m:(m[1] or '') if m[1] is not None or m.start()==0 else ' ',out)
