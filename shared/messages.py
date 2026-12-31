# The bridge never interprets shell commands, edits files, selects tests or
# synthesizes a model reply. Only Claude Code implements the tools.
_READ=('Read','Glob','Grep')
_FILES=('Write','Edit','MultiEdit','NotebookEdit')
_META=('TaskCreate','TaskGet','TaskUpdate','TaskList','TaskStop','TaskOutput','TodoWrite')
_RUN=('Bash','Agent','Task','Skill','EnterPlanMode','ExitPlanMode','WebFetch','WebSearch','ListAgents','SendMessage','ReportFindings','LSP','ListMcpResourcesTool','ReadMcpResourceTool','ToolSearch')
_INTERACTIVE=('AskUserQuestion',)
# Names that may appear in the log. Extension tools could reveal private ones.
_TOOL_NAMES=frozenset(_READ+_FILES+_META+_RUN+_INTERACTIVE)

def _shapes(s):
    if not isinstance(s,str):return ''
    return ''.join(c if (c.isprintable() or c in '\n\t') else ascii(c)[1:-1] for c in s)

def _fenced_text(text):
    fence='\x60'*(max([2]+[len(x) for x in re.findall(r'\x60+',text)])+1)
    return '\n\n'+fence+'text\n'+text+'\n'+fence+'\n\n'

def _literal(text):
    return _fenced_text(_shapes(text))

class _ControlEnded(Exception):
    # No permission response is due after a CLI withdrawal, result or EOF.
    pass

class _ToolDenied(Blocked):
    # Safe, request-local diagnostic. Session and approval checks must never
    # be swallowed here: those still raise Blocked.
    pass

# Text returning from a separate user message is never a button label.
class _Answer:
    def __init__(self,text):
        self.text=text

# Consume one separator (CRLF counts as one). Subsequent whitespace,
# including indentation or Markdown line breaks, belongs to the payload.
_USER_NOTE=re.compile(r'^(回答|反馈)\s+([a-fA-F0-9]{8})(?:\r\n|\s)(.+)$',re.S)
_SEPARATOR=r'(?:\r\n|[：:\s])'
_ADD=re.compile(r'^(?:追加指令|即时追加)'+_SEPARATOR+r'(.+)$',re.S)
_TASK_HEAD=re.compile(r'^(后台任务|可插话|实时对话|连续插话)(?:'+_SEPARATOR+r'|$)')
_TaskInput=collections.namedtuple('_TaskInput','action text')

def _task_input(message):
    head=_TASK_HEAD.match(message)
    return _TaskInput(head[1],message[head.end():]) if head else None

def _valid_text(s):
    return type(s) is str and bool(s.strip())

# Native command boundaries follow the CLI's JavaScript whitespace rules.
# Python split() includes extra control codes and misses the byte order mark.
_CLI_SPACE=re.compile(r'[\t-\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]')
_CLI_RESETS=frozenset(('/clear','/reset','/new'))
_CC_SHORTCUT=re.compile(r'/cc-[A-Za-z0-9_:-]*')

def _cli_head(text):
    if not text.startswith('/'):return ''
    end=_CLI_SPACE.search(text)
    return text[:end.start()] if end else text

def _slash_token(text):
    # Keep main-input slash routing independent of the plain-channel guard.
    if not text.startswith('/'):return ''
    token=text.split(None,1)[0]
    return token if len(token)>1 and '/' not in token[1:] else ''

def _control_prefix(text):
    # Shortcuts are actions only in column one.
    token=_slash_token(text)
    return token=='/wb' or bool(_CC_SHORTCUT.fullmatch(token)) or _cli_head(text) in _CLI_RESETS

def _note_for(turn,prompt):
    m=_USER_NOTE.fullmatch(prompt)
    if not m:return None
    if not turn or not turn.waiting() or getattr(turn,'reply_key','')!=m[2].lower():
        raise Blocked('该问题或审批已结束，或编号不匹配。')
    kind='answer' if m[1]=='回答' else 'feedback'
    if getattr(turn,'reply_kind','')!=kind:raise Blocked('这类回答与当前卡片不匹配。')
    if not m[3].strip():raise Blocked('请填写内容后再提交。')
    return _Answer(m[3])
