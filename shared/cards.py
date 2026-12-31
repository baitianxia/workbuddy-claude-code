class _QuestionCall(dict):
    """Local presentation data follows a card through redelivery, never into its schema."""
    details=''

def _question_card(questions):
    return dict(id='call_'+secrets.token_hex(12),type='function',function=dict(name='AskUserQuestion',
                arguments=json.dumps({'questions':questions},ensure_ascii=False,separators=(',',':'))))

def card(title,question,options):
    return _question_card([dict(header=title,question=question,multiSelect=False,
              options=[dict(label=k,description=v) for k,v in options])])

def _card_payload(pending,body):
    # Only the exact issued questions and the matching result can be answered.
    try:
        expected=json.loads(pending['function']['arguments'])['questions']
        before,answer=body['messages'][-2:]
        c,=before['tool_calls']
        if before['role']!='assistant' or c['function']['name']!='AskUserQuestion':return None
        if answer['role']!='tool' or c['id']!=answer['tool_call_id'] or c['id']!=pending['id']:return None
        args=c['function']['arguments']
        if isinstance(args,str):args=json.loads(args,object_pairs_hook=_unique_pairs)
        if type(args) is not dict:return None
        if c.get('type','function')!='function' or answer.get('name','AskUserQuestion')!='AskUserQuestion':return None
        if answer.get('is_error',False) is not False or set(args)-{'questions','answers'}:return None
        if json.dumps(args['questions'],sort_keys=True)!=json.dumps(expected,sort_keys=True):return None
        raw=answer['content']
        if type(raw) is not str or ('answers' in args and type(args['answers']) is not dict):return None
        return expected,args,raw
    except (Blocked,TypeError,KeyError,ValueError,AttributeError,IndexError,RecursionError):return None

def chosen(pending,body):
    # Both platform loaders require the button-only entry point.
    return _card_choice(SimpleNamespace(pending=pending,reply_kind=''),body)

def response(text,question=None,stream=True):
    id_=uuid.uuid4().hex
    details=getattr(question,'details','')
    if not stream:
        # No collapsible channel in a non-streaming response. Keep the
        # information needed to choose an option, including long previews.
        msg=completion(LABEL,text+details,id_)
        if question:
            item=msg['choices'][0]
            item['finish_reason']='tool_calls'
            item['message']['tool_calls']=[question]
        return 'application/json',json.dumps(msg,ensure_ascii=False).encode()
    chunks=[]
    def frame(delta,reason=None):
        v=_base(LABEL,id_,'chat.completion.chunk')
        v['choices']=[dict(index=0,delta=delta,finish_reason=reason)]
        chunks.append('data: '+json.dumps(v,ensure_ascii=False)+'\n\n')
    frame(dict(role='assistant',content=''))
    if text:frame(dict(content=text))
    if details:frame(dict(reasoning_content=details))
    if question:frame(dict(tool_calls=[dict(question,index=0)]))
    frame({},'tool_calls' if question else 'stop')
    return 'text/event-stream',(''.join(chunks)+'data: [DONE]\n\n').encode()


def _card_names(spec):
    # A question's button can carry its description. Typing just the name of
    # an option still selects it, as it does on a card with short buttons.
    names=[]
    for o in spec['options']:
        note=o['description'].replace(', ','，') if spec['multiSelect'] else o['description']
        names.append(o['label'].removesuffix(' — '+note))
    return names

def _single_card_reply(kind,spec,value):
    labels=[o['label'] for o in spec['options']]
    if value in labels:return value
    names=_card_names(spec)
    if value in names:return labels[names.index(value)]
    # Free text only conveys feedback once the user chose to decline.
    # Unknown text on the initial approval card is not a decision.
    if (kind,spec['header']) not in (('answer','Claude 提问'),('front','前台插话'),('feedback','反馈意见')):
        return None
    if not _card_text(value):return None
    if kind=='front' and not _valid_text(value):return None
    return _Answer(value)


# Only the matching tool result may authorize a grant. WorkBuddy can encode
# typing the exact label in a card identically to picking that option.
def _grant_labels(title,options):
    names={label for label,_ in options}
    if title=='Claude 提问' or not {NO,YES}<=names:return frozenset()
    if len(names)!=len(options):raise Blocked('审批选项冲突，已停止。')
    return frozenset((YES,))
