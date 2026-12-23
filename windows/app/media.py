"""Bundled offline media helpers. Decode only the bytes already approved in WorkBuddy."""
from pathlib import Path
from io import BytesIO
import os, sys, subprocess, tempfile, json, math
import hashlib
from zipfile import ZipFile

# Hashes of the original PyPI wheels. Do not resolve or execute package installers.
WHEELS = {
    "pillow-13.0.0-cp312-cp312-win_amd64.whl": "ff3fe9eb621fbb9db4c4be33ab946f6bac5f98ab50ca8d3260503653656c961b",
    "pillow-13.0.0-cp313-cp313-win_amd64.whl": "9dda0788a9932776a75d8bcc020076edc308ce2508b51f6739a45e3158b3fc42",
    "pillow-13.0.0-cp314-cp314-win_amd64.whl": "f7cbb7a64e7ec664775195e4f81923bc8a93d9451b963f844e59118f63147a7a",
    "pypdf-7.4.2-py3-none-any.whl": "50c057d2928b337757944aff50d9da4f72666381f9f94f3684f490f1380bd3f7"
}

def compatible():
    import sysconfig
    tag = 'cp%d%d' % sys.version_info[:2]
    return [n for n in WHEELS if n.endswith('-py3-none-any.whl') or
            n.endswith(f'-{tag}-{tag}-win_amd64.whl') and sys.implementation.name=='cpython'
            and not sysconfig.get_config_var('Py_GIL_DISABLED') and sysconfig.get_platform()=='win-amd64']

def lib(home):
    stamp=hashlib.sha256(''.join(WHEELS.values()).encode()).hexdigest()[:12]
    return home/('media-'+sys.implementation.cache_tag+'-'+stamp)

def available(home):
    directory=lib(home)
    return directory.resolve()==directory and all((directory/n/'__init__.py').is_file() for n in ['PIL','pypdf'])

def unpack(folder,target):
    names=compatible()
    if len(names)!=2:
        raise ValueError('离线图片与 PDF 组件需要标准 x64 Python 3.12、3.13 或 3.14。')
    for name in names:
        path=folder/name
        if path.resolve(strict=True)!=path or not path.is_file() or path.stat().st_size>12*1024*1024:
            raise ValueError('离线组件路径或大小异常。')
        blob=path.read_bytes()
        if hashlib.sha256(blob).hexdigest()!=WHEELS[name]:
            raise ValueError('离线组件校验失败，请重新完整解压安装包。')
        # Purelib/platlib wheels only. Copy package and license files into a new
        # private directory, without touching site-packages, PATH or pip.
        with ZipFile(BytesIO(blob)) as archive:
            for item in archive.infolist():
                parts=item.filename.split('/')
                if (len(parts)<2 or any(not part or part in ('.','..') or ':' in part or chr(92) in part for part in parts)
                        or (parts[0] not in ('PIL','pypdf') and not parts[0].endswith('.dist-info'))):
                    raise ValueError('离线组件内容异常。')
                parent=target
                for part in parts[:-1]:
                    parent=parent/part
                    parent.mkdir(mode=0o700,exist_ok=True)
                flags=os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os,'O_BINARY',0)
                with os.fdopen(os.open(parent/parts[-1],flags,0o600),'wb') as f:
                    f.write(archive.read(item))

def verify(directory):
    test="""import sys, io
sys.path.insert(0,sys.argv[1])
from PIL import Image
from pypdf import PdfReader
for fmt in ('JPEG','PNG'):
    buf=io.BytesIO()
    Image.new('RGB',(4,5),'white').save(buf,fmt)
    with Image.open(buf) as im:
        im.load()
        assert im.size==(4,5)
"""
    subprocess.run([sys.executable,'-I','-B','-X','utf8','-c',test,str(directory)],
                   stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                   cwd=directory,check=True,timeout=30,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))

def shape(width,height,rgb):
    # Restrict labels to high-confidence, flat, single-colour geometric figures.
    def diff(a,b):return max(abs(int(x)-int(y)) for x,y in zip(a,b))
    bg=rgb[0]
    if any(diff(bg,rgb[i])>10 for i in (width-1,len(rgb)-width,-1)):return {}
    hits=[i for i,p in enumerate(rgb) if diff(p,bg)>35]
    if len(hits)<40 or len(hits)>.92*len(rgb):return {}
    y0=hits[0]//width;y1=hits[-1]//width
    x0=min(i%width for i in hits);x1=max(i%width for i in hits)
    w=x1-x0+1;h=y1-y0+1
    if min(w,h)<10:return {}
    fg=rgb[((y0+y1)//2)*width+(x0+x1)//2]
    if diff(fg,bg)<35 or sum(diff(fg,rgb[i])<=16 for i in hits)<.90*len(hits):return {}
    ratio=len(hits)/(w*h)
    if ratio>.98:name='正方形' if .96<w/h<1.04 else '矩形'
    elif abs(ratio-math.pi/4)<.04:
        fits=sum(((2*(i%width-x0)+1-w)/w)**2+((2*(i//width-y0)+1-h)/h)**2<=1.02 for i in hits)
        if fits<.97*len(hits):return {}
        name='圆形' if .94<w/h<1.06 else '椭圆形'
    else:return {}
    return dict(bg=list(bg),fg=list(fg),shape=name)

# Fixed PowerShell program. Input is a literal path to our private PNG, never
# project text or a command assembled from the image name.
OCR=r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.IRandomAccessStreamWithContentType,Windows.Storage.Streams,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.SoftwareBitmap,Windows.Graphics.Imaging,ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrResult,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null
$script:method=[System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -like 'IAsyncOperation*' } | Select-Object -First 1
function Wait-WbOperation($op,[type]$type){
  $task=$script:method.MakeGenericMethod($type).Invoke($null,@($op))
  return $task.GetAwaiter().GetResult()
}
$file=Wait-WbOperation ([Windows.Storage.StorageFile]::GetFileFromPathAsync($env:WB_PNG)) ([Windows.Storage.StorageFile])
$stream=Wait-WbOperation ($file.OpenReadAsync()) ([Windows.Storage.Streams.IRandomAccessStreamWithContentType])
$decoder=Wait-WbOperation ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap=Wait-WbOperation ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine=[Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if($null -eq $engine){exit 2}
$result=Wait-WbOperation ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
[Console]::Write($result.Text)
"""
def ocr(img):
    if os.name!='nt':return ''
    system=Path(os.environ['SystemRoot'])
    exe=system/'System32/WindowsPowerShell/v1.0/powershell.exe'
    with tempfile.TemporaryDirectory() as d:
        p=Path(d)/'local.png'
        img.convert('RGBA').save(p)
        env={k:os.environ[k] for k in ('SystemRoot','WINDIR','TEMP','TMP','USERPROFILE','APPDATA','LOCALAPPDATA') if k in os.environ}
        env.update(WB_PNG=str(p),PATH=str(system/'System32'),PSModulePath=str(exe.parent/'Modules'))
        try:
            a=subprocess.run([str(exe),'-NoLogo','-NoProfile','-NonInteractive','-Command',OCR],
                 stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=18,
                 cwd=d,creationflags=subprocess.CREATE_NO_WINDOW,env=env)
            if a.returncode==0:return a.stdout.decode('utf-8-sig').strip()
        except (OSError,UnicodeError,subprocess.TimeoutExpired):pass
    return ''
def decode(raw):
    if not raw or len(raw)>4*1024*1024:raise ValueError()
    if raw.startswith(b'%PDF-'):
        from pypdf import PdfReader
        doc=PdfReader(BytesIO(raw),strict=True)
        if doc.is_encrypted or not 1<=len(doc.pages)<=24:raise ValueError()
        parts=[]
        for i,page in enumerate(doc.pages,1):
            text=(page.extract_text() or '').strip()
            if text:parts.append('[Page '+str(i)+']\n'+text)
            if sum(len(s.encode('utf8')) for s in parts)>32000:raise ValueError()
        if not parts:raise ValueError()
        return dict(pdf='\n'.join(parts),pages=len(doc.pages))
    from PIL import Image, ImageOps
    with Image.open(BytesIO(raw),formats=['PNG','JPEG']) as im:
        if max(im.size)>4096 or im.width*im.height>8000000 or getattr(im,'n_frames',1)>1:raise ValueError()
        img=ImageOps.exif_transpose(im).convert('RGBA')
        base=Image.new('RGB',img.size,'white')
        base.paste(img,mask=img.getchannel('A'))
        out=dict(width=base.width,height=base.height)
        thumb=base.copy()
        thumb.thumbnail((320,320))
        out.update(shape(thumb.width,thumb.height,list(thumb.get_flattened_data())))
        if 'shape' not in out:
            text=ocr(base)
            if text:out.update(ocr=text[:6000],truncated=len(text)>6000,vision=True)
        return out
def analyze(raw):
    home=Path(__file__).resolve().parents[3]
    if not available(home):raise ValueError('图片和 PDF 组件未就绪。请完整解压新版安装包，重新运行 01-Setup.cmd。')
    try:
        z=subprocess.run([sys.executable,'-I','-B','-X','utf8',str(Path(__file__).resolve())],input=raw,
                         cwd=home,timeout=30,check=True,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        return json.loads(z.stdout)
    except (ValueError,subprocess.SubprocessError,OSError):
        raise ValueError('无法解析该附件。请检查图片大小或 PDF 的文字层、页数和加密状态。') from None
if __name__=='__main__':
    sys.path.insert(0,str(lib(Path(__file__).resolve().parents[3])))
    print(json.dumps(decode(sys.stdin.buffer.read(4194305)),ensure_ascii=True))

