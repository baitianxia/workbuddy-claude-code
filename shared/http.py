def _chat_body(raw):
    # Object-valued arguments arrive inside the HTTP JSON. Check them before
    # the normal decoder can discard duplicate answers or routing fields.
    invalid=object()
    ambiguous=False
    def unique(items):
        nonlocal ambiguous
        obj=dict(items)
        if len(obj)==len(items):return obj
        ambiguous=True
        return invalid
    def tainted(value):
        if type(value) is dict:return any(map(tainted,value.values()))
        if type(value) is list:return any(map(tainted,value))
        return value is invalid
    try:
        body=json.loads(raw,object_pairs_hook=unique)
        if not ambiguous:return body
        # An invalid argument object spoils only its own card. WorkBuddy
        # may resend old cards alongside a fresh choice or the next turn.
        rows=body.get('messages') if type(body) is dict else None
        if type(rows) is not list:raise ValueError
        for row in rows:
            if type(row) is not dict or row.get('role')!='assistant':continue
            calls=row.get('tool_calls')
            if type(calls) is not list:continue
            for call in calls:
                fn=call.get('function') if type(call) is dict else None
                if type(fn) is dict and fn.get('name')=='AskUserQuestion' and tainted(fn.get('arguments')):
                    fn['arguments']=None
        # A duplicate outside the arguments could change which request is routed.
        if tainted(body):raise ValueError
        return body
    except RecursionError:raise ValueError from None


class API(BaseHTTPRequestHandler):
    def log_message(self,*args):pass

    def allowed(self):
        if (self.client_address[0]!=HOST or self.headers.get_all('Host')!=[f'{HOST}:{PORT}'] or
            'Origin' in self.headers or 'Sec-Fetch-Site' in self.headers or 'Transfer-Encoding' in self.headers):
            return False
        auth=self.headers.get_all('Authorization',[])
        return len(auth)==1 and secrets.compare_digest(auth[0].encode(),b'Bearer '+self.server.key.encode())

    def output(self,status,data,mime='application/json'):
        if not isinstance(data,bytes):data=json.dumps(data,ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type',mime+'; charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Length',str(len(data)))
        self.send_header('Connection','close')
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def do_GET(self):
        if not self.allowed():return self.output(403,{})
        if self.path!='/v1/models':return self.output(404,{})
        self.output(200,dict(object='list',data=[dict(id=LABEL,object='model',owned_by='local')]))

    def control(self):
        try:
            if len(self.headers.get_all('Content-Length',[]))!=1:raise ValueError
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=65536:raise ValueError
            data=json.loads(self.rfile.read(n),object_pairs_hook=_unique_pairs)
            if not isinstance(data,dict):raise ValueError
            request=data.get('request',{})
            if type(request) is not dict:raise ValueError
            actions=[data[key] for key in ('action','type') if key in data]
            if 'subtype' in request:actions.append(request['subtype'])
            stops=('cancel','abort','stop','interrupt')
            if not any(a in stops for a in actions):return self.output(200,{'interrupted':False})
            # Extra action fields may invalidate a stop, never initiate it.
            if any(obj[k] not in stops for obj in (data,request)
                   for k in ('action','type','subtype') if k in obj):raise ValueError
            if self.headers.get('X-Agent-Type','main').lower()!='main':
                return self.output(200,{'interrupted':False})
            sid=_header(self.headers,'x-conversation-id')
            rid=_header(self.headers,'x-conversation-request-id')
            ok=self.server.one.interrupt(sid,rid,Output(self,False))
            return self.output(200,{'interrupted':ok})
        except (AttributeError,TypeError,ValueError,RecursionError):return self.output(400,{})


    def signal_request(self,kind):
        notify=getattr(self.server,'on_request',None)
        if notify:notify(kind)

    def do_POST(self):
        out=None
        complete=False
        try:
            if not self.allowed():return self.output(403,{})
            if any(len(self.headers.get_all(k,[]))>1 for k in (
                    'X-Agent-Type','X-Conversation-ID','X-Conversation-Request-ID','X-Conversation-Message-ID')):
                return self.output(400,{})

            if self.path=='/v1/chat/completions/control':
                return self.control()

            if self.path!='/v1/chat/completions':
                self.signal_request('path')
                return self.output(404,{})
            if self.headers.get_content_type()!='application/json' or len(self.headers.get_all('Content-Length',[]))!=1:
                return self.output(400,{})
            n=int(self.headers['Content-Length'])
            # WorkBuddy repeats the whole conversation in every request.
            if not 0<n<=256*1024*1024:return self.output(413,{})
            body=_chat_body(self.rfile.read(n))
            if not isinstance(body,dict):return self.output(400,{})

            if _WIN_ORIGIN:
                # A connection check has no conversation ID. Reject a bad model
                # there so the client cannot mistake an HTTP 200 for success.
                main='X-Conversation-ID' in self.headers and self.headers.get('X-Agent-Type','main').lower()=='main'
                name=bridge_id(body.get('model'))
                if not name:
                    self.signal_request('mismatch' if main else 'probe_mismatch')
                    if not main:
                        return self.output(400,{'error':{'message':model_hint(),'type':'invalid_request_error','param':'model'}})
                else:
                    self.signal_request('chat' if main else 'probe')
            out=Output(self,body.get('stream') is True)
            out.start()
            try:answer,question=self.server.one.dispatch(self.headers,body,out)
            except (Blocked,ValueError) as e:answer,question=str(e),None
            except (KeyError,TypeError,AttributeError,IndexError):answer,question='请求格式不匹配，未执行。',None
            if not out.live:
                mime,data=response(answer,question,False)
                self.output(200,data,mime)
                complete=True
                return
            if not out.parts and answer:out.emit(answer)
            if question:
                out.role()
                out.progress(getattr(question,'details',''))
                out.frame(dict(tool_calls=[dict(question,index=0)]))
            out.frame({},'tool_calls' if question else 'stop')
            out.send(b'data: [DONE]\n\n')
            complete=True
        except (Cancelled,OSError):
            pass
        except (ValueError,TypeError):
            if not out or not out.started:self.output(400,{})
        finally:
            if out:
                if complete:out.delivered()
                else:out.delivery_failed()
