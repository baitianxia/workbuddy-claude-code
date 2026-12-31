# One Claude Code AskUserQuestion maps to one WorkBuddy card. Only the
# native question channel accepts multiple selections or multiple answers.

def _nq_questions(data):
    """The questions as sent, with absent optional fields filled in for display."""
    rows=data.get('questions') if type(data) is dict else None
    if type(rows) is not list or not rows:return None
    questions=[]
    for q in rows:
        options=q.get('options') if type(q) is dict else None
        if type(options) is not list or not options or type(q.get('question')) is not str:return None
        if not all(type(o) is dict and type(o.get('label')) is str for o in options):return None
        text=lambda value:value if type(value) is str else ''
        questions.append(dict(question=q['question'],header=' '.join(text(q.get('header')).split()),multiSelect=q.get('multiSelect') is True,
            options=[dict(label=o['label'],description=text(o.get('description')),preview=text(o.get('preview'))) for o in options]))
    return questions


def _nq_labels(options):
    # A button is one line of its own. The reply is matched by position.
    labels=[' '.join(o['label'].split()) for o in options]
    if len(set(labels))==len(labels) and all(labels):return labels
    return [f'{i} · {label}' for i,label in enumerate(labels,1)]


_NQ_SKIP=('skip','skip_question','skip_interview','chat_about_this')
_NQ_CANCEL='取消回答'

def _nq_skip(value):
    # Protocol markers are ASCII. Unicode case folding can turn an actual
    # answer (e.g. ſkip) into an apparent cancellation.
    return value.isascii() and value.lower() in _NQ_SKIP

def _nq_details(q,number=None,*,full=False):
    # What the buttons cannot carry goes into the expandable section above the
    # card as inert text: previews, or everything if the buttons stay short.
    chunks=[]
    for i,o in enumerate(q['options'],1):
        preview=o.get('preview','').strip()
        if not full and not preview:continue
        line=f"{i} · {o['label']}"
        if full and o['description']:line+=' — '+o['description']
        if preview:line+='\n'+o['preview']
        chunks.append(line)
    if not chunks:return ''
    fence='\x60'*3
    body='\n'.join(chunks).replace('\x60','｀')
    title=f'第 {number} 题' if number else 'Claude 提问'
    return '\n\n**'+title+(' · 选项详情' if full else ' · 选项预览')+'**\n\n'+fence+'text\n'+body+'\n'+fence+'\n\n'


_NQ_BUTTON=160

def _nq_buttons(labels,options,multi=False):
    """Put each description on its button. WorkBuddy displays only the label.

    The reply is matched by position, so Claude Code still gets its original
    label. Returns None if a button would be too long or no longer unique.
    """
    rows=[]
    for label,o in zip(labels,options):
        note=' '.join(o['description'].split())
        # WorkBuddy joins several selections with this separator.
        if multi:note=note.replace(', ','，')
        rows.append(label+' — '+note if note else label)
    return rows if len(set(rows))==len(rows) and all(len(r)<=_NQ_BUTTON for r in rows) else None


def native_question(turn,data):
    """Return one complete updatedInput. UI-only labels never become grants."""
    if getattr(turn,'refused',False):return None
    if not getattr(turn,'can_ask',True):
        raise _ToolDenied('客户端未提供提问通道，卡片未展示，用户未作选择。')
    questions=_nq_questions(data)
    if questions is None:raise _ToolDenied('问卷格式不完整，卡片未展示，用户未作选择。')
    if len(questions)==1 and not questions[0].get('multiSelect'):
        values=_nq_single(turn,questions[0])
    else:
        values=_nq_form(turn,questions)
    if getattr(turn,'refused',False):return None
    if isinstance(values,_Answer) and len(questions)==1:
        return dict(data,answers={questions[0]['question']:values.text})
    if values is None:return None  # Explicit cancellation from the card channel.
    if type(values) is not list or len(values)!=len(questions) or all(v is None for v in values):
        raise _ToolDenied('无法核实问卷回传，未提交答案。')
    answers={}
    annotations={}
    for q,value in zip(questions,values):
        # A complete submission may explicitly skip a row. Keep the
        # original questions, but never invent an answer or annotation.
        if value is None:continue
        indices,custom=value
        selected=[q['options'][i] for i in indices]
        parts=[o['label'] for o in selected]
        if custom:parts.append(custom)
        answers[q['question']]=', '.join(parts)
        if not custom and len(selected)==1 and selected[0].get('preview','').strip():
            annotations[q['question']]={'preview':selected[0]['preview']}
    result=dict(data,answers=answers)
    if annotations:result['annotations']=annotations
    return result


def _nq_single_labels(options):
    # WorkBuddy owns layout and echoes the visible text. Slicing a label
    # can split a grapheme or hide the only difference between choices.
    labels=_nq_labels(options)
    for i,label in enumerate(labels):
        if label==_NQ_CANCEL or _nq_skip(label):
            # Another real option may already be the quoted spelling.
            while label in labels:label='「'+label+'」'
            labels[i]=label
    return labels


def _nq_single(turn,q):
    # Keep the existing single-answer buttons and free-text shortcut.
    summary=(q['header']+' · ' if q['header'] else '')+' '.join(q['question'].split())+'（单选，回答不授权操作）'
    labels=_nq_single_labels(q['options'])
    buttons=_nq_buttons(labels,q['options'])
    options=[(label,' '.join(o['description'].split())) for label,o in zip(buttons or labels,q['options'])]
    lookup={label:index for index,(label,_) in enumerate(options)}
    if len(options)<4:options.append((_NQ_CANCEL,'放弃本次回答。'))
    reply=turn.request('Claude 提问',summary,options,details=_nq_details(q,full=not buttons))
    if isinstance(reply,_Answer):return reply
    if reply is None or reply==_NQ_CANCEL:return None
    if type(reply) is not str or reply not in lookup:raise _ToolDenied('无法核实单选回传，未提交答案。')
    return [([lookup[reply]],'')]

def _nq_form(turn,questions):
    specs=[]
    details=[]
    draft_labels=[]
    for i,q in enumerate(questions,1):
        multi=q.get('multiSelect',False)
        kind='多选' if multi else '单选'
        # The desktop uses the displayed question as a line key. Keep it
        # single-line, distinct and free of the result separator.
        header=q['header']
        text=(header+' · ' if header else '')+' '.join(q['question'].split())
        prefix=f'{i}. ' if len(questions)>1 else ''
        if not header or len(header.encode('utf-16-le'))>24:header=kind
        text=text.replace('→','➜').replace('->','➜')
        # WorkBuddy joins selections with ", " and uses "skip" for blanks.
        # Number the whole row when escaping so labels cannot collide.
        labels=_nq_labels(q['options'])
        draft_labels.append(labels)
        if multi:
            if any(_nq_skip(label) or ', ' in label for label in labels):
                labels=[f'{i} · '+label.replace(', ','，') for i,label in enumerate(labels,1)]
        else:
            labels=_nq_single_labels(q['options'])
        buttons=_nq_buttons(labels,q['options'],multi)
        details.append(_nq_details(q,i if len(questions)>1 else None,full=not buttons))
        options=[dict(label=label,description=' '.join(o['description'].split()))
                 for label,o in zip(buttons or labels,q['options'])]
        specs.append(dict(header=header,question=prefix+kind+' · '+text,multiSelect=multi,options=options))
    return turn.request('Claude 提问','',[],questions=specs,details=''.join(details),draft_labels=draft_labels)


_EL_SKIP,_EL_CANCEL='不填写','取消填写'

def _el_field(key,spec,required):
    """Turn one property of the server's schema into a question and its values."""
    source=spec.get('items') if spec.get('type')=='array' and isinstance(spec.get('items'),dict) else spec
    values=source.get('enum')
    names=source.get('enumNames')
    if spec.get('type')=='boolean':values,names=[True,False],['是','否']
    elif not isinstance(values,list):
        rows=[row for row in source.get('oneOf') or source.get('anyOf') or () if isinstance(row,dict) and 'const' in row]
        values,names=[row['const'] for row in rows],[row.get('title') for row in rows]
    names=[str(names[i]) if isinstance(names,list) and i<len(names) and names[i] else str(value) for i,value in enumerate(values)]
    text=str(spec.get('title') or key)+('（必填）' if required else '')
    if spec.get('description'):text+=' · '+str(spec['description'])
    if 2<=len(values)<=4:
        options=[dict(label=name,description='',preview='') for name in names]
    else:
        if values:text+=' · 可填：'+'、'.join(names)
        options=[dict(label=_EL_SKIP,description='',preview=''),dict(label=_EL_CANCEL,description='',preview='')]
        if 'default' in spec:options.insert(0,dict(label='使用默认值 '+str(spec['default']),description='',preview=''))
    question=dict(question=text,header='',multiSelect=spec.get('type')=='array' and 2<=len(values)<=4,options=options)
    return question,values,names


def _el_value(spec,values,names,text):
    # Claude Code and the server validate the content. Only restore its type.
    if spec.get('type')=='array':return [_el_value({},values,names,part.strip()) for part in re.split('[,，、]',text) if part.strip()]
    if text in names:return values[names.index(text)]
    with contextlib.suppress(ValueError):
        if spec.get('type')=='integer':return int(text)
        if spec.get('type')=='number':return float(text)
    return text


def mcp_elicitation(turn,request):
    """Relay an MCP server's request for input. Return the answer in its own terms."""
    if not getattr(turn,'can_ask',True):return dict(action='cancel')
    name=_shapes(str(request.get('mcp_server_name') or 'MCP'))
    lines=[str(request[key]) for key in ('message','url') if request.get(key)]
    turn.show_request('**MCP '+name+' 请求填写信息**'+_literal('\n'.join(lines) or name))
    schema=request.get('requested_schema')
    fields=schema.get('properties') if isinstance(schema,dict) else None
    if request.get('mode')=='url' or not isinstance(fields,dict) or not fields:
        choice=turn.request('MCP 请求',name+' · '+' '.join((lines or [''])[0].split()),[('继续','同意，或已在网页中完成。'),('拒绝','不提供信息。')])
        return dict(action={'继续':'accept','拒绝':'decline'}.get(choice if type(choice) is str else None,'cancel'),
                    **({'content':{}} if choice=='继续' and request.get('mode')!='url' else {}))
    order=request.get('property_order')
    keys=[key for key in (order if isinstance(order,list) else fields) if isinstance(fields.get(key),dict)]
    required=schema.get('required') if isinstance(schema.get('required'),list) else ()
    content={}
    for start in range(0,len(keys),4):
        group=keys[start:start+4]
        rows=[_el_field(key,fields[key],key in required) for key in group]
        questions=[row[0] for row in rows]
        replies=(_nq_single(turn,questions[0]) if len(questions)==1 and not questions[0]['multiSelect'] else _nq_form(turn,questions))
        if isinstance(replies,_Answer):replies=[([],replies.text)]
        if type(replies) is not list or len(replies)!=len(group):return dict(action='cancel')
        for key,(question,values,names),reply in zip(group,rows,replies):
            if reply is None:continue
            indices,text=reply
            picked=[question['options'][i]['label'] for i in indices]
            if _EL_CANCEL in picked:return dict(action='decline')
            spec=fields[key]
            if text:value=_el_value(spec,values,names,text)
            elif 2<=len(values)<=4 and indices:value=[values[i] for i in indices] if question['multiSelect'] else values[indices[0]]
            elif picked and picked[0]!=_EL_SKIP:value=spec['default']
            else:continue
            if question['multiSelect'] and text and indices:value=[values[i] for i in indices]+value
            content[key]=value
    return dict(action='accept',content=content)


def _log_card_return(bridge,turn,selected):
    # A question can use the same visible label as a permission button.
    choice=None
    if getattr(turn,'reply_kind','')!='answer' and selected in (NO,YES):
        choice=selected
    _live_log(bridge,'card_return',matched=bool(selected),typed=isinstance(selected,_Answer),choice=choice)


_DRAFT_COMMANDS=frozenset(('答题草稿','暂存答案','清除答案','提交答案'))

def _card_text(value):
    # Only the questionnaire decoder interprets skip markers. At this point
    # the value is a free-text field, including on feedback and steering cards.
    return type(value) is str and bool(value.strip())

def _nq_rows(specs,args,raw,*,partial=False):
    # Only an exact issued prompt starts a row. Other lines are part of
    # the current answer. A missing key leaves a draft alone. An explicit
    # None revokes only that question's previous automatically recovered value.
    prompts={q['question'] for q in specs}
    rows={}
    current=None
    foreign=False
    # A line break between prompts is framing. A line break inside an
    # answer belongs to the user, even if the client mixes LF and CRLF.
    separator=''
    lines=raw.split('\n')
    for i,line in enumerate(lines):
        crlf=i+1<len(lines) and line.endswith('\r')
        if crlf:line=line[:-1]
        marked=line.startswith((' · ','· '))
        body=line.removeprefix(' · ') if line.startswith(' · ') else line.removeprefix('· ')
        # Misaligned repeats of an issued prompt are ambiguous too. Do
        # not consume one as a continuation of a free-text answer.
        aligned=line.lstrip().removeprefix('·').lstrip()
        prompt=next((q for q in prompts if body.startswith(q+' → ') or
                     (aligned.startswith(q) and aligned[len(q):].lstrip().startswith('→'))),None)
        if prompt is not None:
            current=prompt
            if not body.startswith(prompt+' → ') or (not marked and 'answers' not in args) or prompt in rows:
                rows[prompt]=None
            else:rows[prompt]=[body[len(prompt)+3:]]
        elif current is None or (line.lstrip().startswith('·') and '→' in body):
            foreign=True
            current=None
        elif rows[current] is not None:rows[current].extend((separator,line))
        separator='\r\n' if crlf else '\n'
    values={q:''.join(parts) if parts is not None else None for q,parts in rows.items()}
    if 'answers' in args:
        answers=args['answers']
        foreign=foreign or not answers.keys()<=prompts
        for q in rows.keys() | (answers.keys() & prompts):
            a=answers.get(q)
            visible=values.get(q)
            if type(a) is not str or visible is None or a.replace('\r\n','\n')!=visible.replace('\r\n','\n'):
                values[q]=None
            else:values[q]=a
    if not partial and (foreign or values.keys()!=prompts or None in values.values()):return None
    if foreign:return {q:None for q,v in values.items() if v is None}
    return values

def _nq_parse(spec,value):
    # The desktop appends one custom field after all selected options.
    # Match issued labels first. Only the remaining text consumes the
    # free-text budget, and commas in that text stay intact.
    labels=[o['label'] for o in spec['options']]
    names=_card_names(spec)
    indices=[]
    while True:
        label,sep,rest=value.partition(', ') if spec['multiSelect'] else (value,'','')
        index=labels.index(label) if label in labels else names.index(label) if label in names else None
        if index is None or index in indices:
            # WorkBuddy flattens the custom field with the same separator.
            # A repeated label can start prose, but a list of just
            # duplicate selections is ambiguous and needs a new card.
            # A skip marker controls a whole row only. After a selection
            # the same text is the user's literal custom answer.
            if not _card_text(value):return None
            if index is not None and all(part in labels or part in names for part in value.split(', ')):return None
            break
        indices.append(index)
        value=rest
        if not sep:break
    return indices,value

def _nq_skip_all(specs,raw):
    # WorkBuddy's close button returns the displayed questions verbatim.
    # A partial list, a changed prompt or extra prose is not a cancellation.
    lines=['The user chose not to answer these questions.',
           'Continue the current task using the information already available.',
           '', 'Questions skipped:']
    for spec in specs:
        lines.extend(['- "'+spec['question']+'"','  (No answer provided)'])
    return raw.replace('\r\n','\n')=='\n'.join(lines)

def _card_reply(turn,body):
    """Authenticate once per callback. Return selection, explicit skip and draft rows."""
    payload=_card_payload(turn.pending,body)
    if not payload:return None,False,None
    specs,args,raw=payload
    kind=getattr(turn,'reply_kind','')
    single=len(specs)==1 and not specs[0]['multiSelect']
    if not single and kind!='answer':return None,False,None
    # A question skip is not a decision on a pending permission request.
    # An SDK denial alone does not tell us what the user chose.
    # A bare row marker cannot account for several questions. The first
    # line of a truncated desktop skip report is not the complete report.
    if kind=='answer' and not args.get('answers') and (
            _nq_skip_all(specs,raw) or raw=='User declined to answer questions'
            or len(specs)==1 and (_nq_skip(raw) or raw=='The user chose not to answer these questions.')):
        return None,True,None
    rows=_nq_rows(specs,args,raw,partial=not single)
    if not rows:return None,False,None
    if single:
        spec=specs[0]
        prompt=spec['question']
        prefix=' · '+prompt+' → '
        if 'answers' not in args and not raw.startswith(prefix):return None,False,None
        value=rows[prompt]
        if kind=='answer' and _nq_skip(value):return None,True,None
        return _single_card_reply(kind,spec,value),False,None
    # Preserve the issued order even when the client sends rows out of order.
    parsed={}
    invalid=False
    for i,q in enumerate(specs,1):
        if q['question'] in rows:
            value=rows[q['question']]
            if value is not None and _nq_skip(value):
                parsed[i]=None
            else:
                parsed[i]=_nq_parse(q,value) if value is not None else None
                if parsed[i] is None:invalid=True
    if len(parsed)==len(specs) and not invalid:
        if all(value is None for value in parsed.values()):return None,True,None
        return list(parsed.values()),False,None
    return None,False,parsed

def _card_choice(turn,body):
    return _card_reply(turn,body)[0]


class _QuestionDraft:
    """Explicit, in-memory answers to one live CLI question, never an approval."""
    def __init__(self,specs,draft_labels):
        self.key=secrets.token_hex(4)
        self.specs=specs
        # Parse the desktop's escaped labels, but show the exact CLI answers.
        self.labels=draft_labels
        self.answers={}
        self.manual=set()
        self.confirm=None

    def progress(self):
        return f'答题草稿 {self.key} · 已暂存 {len(self.answers)} / {len(self.specs)} 题'

    def show(self):
        rows=[]
        for i,spec in enumerate(self.specs,1):
            rows.append(spec['question'])
            options=self.labels[i-1]
            rows.extend(f'  {j} · {text}' for j,text in enumerate(options,1))
            if i not in self.answers:rows.append('  未填写')
            else:
                indices,custom=self.answers[i]
                selected=[options[n] for n in indices]
                if custom:selected.append(custom)
                rows.append('  已填 · '+', '.join(selected))
        if len(self.answers)==len(self.specs):
            if not self.confirm:self.confirm=secrets.token_hex(4)
            submit=f'请核对全部答案，再发送「/wb 提交答案 {self.confirm}」。'
        else:submit='填完后会显示提交确认码。'
        # Question and answer validation already checked control characters.
        # Preserve allowed emoji joiners inside a collision-free code fence.
        return (self.progress()+_fenced_text('\n'.join(rows))+
                f'「/wb 暂存答案 {self.key} 题号 选项号」多选用逗号分隔，可在空格后补充文字。'
                f'单独填文字用「/wb 暂存答案 {self.key} 题号 文字 内容」。'
                f'「/wb 清除答案 {self.key} 题号」只清除该题。'+submit)

    def preserve(self,partial):
        # Only salvage unambiguous lines of a partial, authenticated card.
        # Never submit these answers, assume defaults or overwrite manual edits.
        self.confirm=None
        if not partial:return
        for i,answer in partial.items():
            if i in self.manual:continue
            # Do not offer an older automatic value for a newly invalid row.
            if answer is None:self.answers.pop(i,None)
            else:self.answers[i]=answer

    def apply(self,msg):
        if msg=='答题草稿':return self.show()
        parts=msg.split(None,3)
        action=parts[0]
        if action=='提交答案':
            if len(parts)!=2 or parts[1]!=self.confirm or len(self.answers)!=len(self.specs):
                return '答案不完整或确认码已失效，请用「/wb 答题草稿」重新核对。'
            return [self.answers[i] for i in range(1,len(self.specs)+1)]
        if (len(parts)<3 or parts[1]!=self.key or not re.fullmatch(r'[1-4]',parts[2])
                or int(parts[2])>len(self.specs)):
            return '请用「/wb 答题草稿」核对当前问卷编号和题号。'
        i=int(parts[2])
        if action=='清除答案' and len(parts)==3:
            self.answers.pop(i,None)
        elif action=='暂存答案' and len(parts)>=4:
            spec=self.specs[i-1]
            raw,*body=re.split(r'\r\n|\s',parts[3],maxsplit=1)
            custom=body[0] if body else ''
            if raw=='文字' and custom:indices=[]
            elif re.fullmatch(r'[1-4](?:[,，][1-4]){0,3}',raw):
                indices=[int(s)-1 for s in re.split('[,，]',raw)]
                if len(set(indices))!=len(indices) or max(indices)>=len(spec['options']):
                    return '请核对本题选项编号，不可重复。'
                if not spec['multiSelect'] and (len(indices)!=1 or custom):
                    return '单选题请选择一项，或改用「文字 内容」单独作答。'
            else:return '请填写选项编号、逗号分隔的多选编号或「文字 内容」。'
            if custom and not _card_text(custom):
                return '答案格式无效，请重新填写。'
            self.answers[i]=(indices,custom)
        else:return '请用「/wb 答题草稿」查看操作格式。'
        self.manual.add(i)  # An explicit clear also wins over partial recovery.
        self.confirm=None
        return self.show()


def _draft_action(b,st,turn,proof,can_ask,key,msg):
    # Called with state.lock held. Only a matching visible question can
    # consume explicit draft submission. Saving drafts never wakes the CLI.
    if (st.meta or getattr(turn,'desktop_proof',False)) and not proof:
        raise Blocked('未核实答题请求的来源。')
    _scope(st,b)
    with st.io:
        _claim_input(st,key)
        draft=getattr(turn,'draft',None)
        if (not draft or turn is not st.current or not turn.waiting()
                or turn.reply_kind!='answer' or not getattr(turn.job,'waiting_on',None)
                or turn.detached or turn.pending is not turn.shown_tool):
            return '当前没有可编辑的提问卡。若连接已断开，请先发送「/wb 接回任务」。'
        result=draft.apply(msg)
        if type(result) is str:return result
        if not can_ask:return '请开启工具调用，再提交答案。草稿已保留。'
        turn.resume_card(key[0],result)
        return None
