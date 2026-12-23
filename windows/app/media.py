"""Optional media helpers. Decode only the bytes already approved in WorkBuddy."""
from pathlib import Path
from io import BytesIO
import os, sys, subprocess, tempfile, json, math
def lib(home):return home/('media-'+sys.implementation.cache_tag)
def available(home):
    directory=lib(home)
    return directory.resolve()==directory and all((directory/n/'__init__.py').is_file() for n in ['PIL','pypdf'])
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
        out.update(shape(thumb.width,thumb.height,list(thumb.getdata())))
        if 'shape' not in out:
            text=ocr(base)
            if text:out.update(ocr=text[:6000],truncated=len(text)>6000,vision=True)
        return out
def analyze(raw):
    home=Path(__file__).resolve().parents[3]
    if not available(home):raise ValueError('未安装本机图片和 PDF 组件。请重跑安装并选择可选组件。')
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

