import logging
import json
import re
from fastapi import FastAPI,Depends,HTTPException,Response,UploadFile,File,Request,Body
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import select
from .db import get_db,SessionLocal
from .config import settings
from .models import *
from .schemas import *
from .ollama import generate, generate_stream
from .rag import index,search,search_all_projects
from .context import build
from .continuity import update_character_states, check_continuity
from .auth import AuthMiddleware
from .llm_queue import PurposeMiddleware, snapshot as llm_queue_snapshot, set_project as llm_set_project
from .cors import DynamicCORSMiddleware
from . import export as export_mod
from . import translator
from . import cover as cover_mod
from . import digest as digest_mod
from . import runtime_config as rc
from . import file_sync
from .revisions import snapshot_revision
import asyncio
from .auto_writer import run_job, running as auto_write_running
from .importer import run_import_job, running as import_running
from . import narou_import as ni
from . import connection_test
from . import backup as backup_mod
from editor_common.users import ensure_bootstrap_user, get_or_create_oauth_user, authenticate_user, change_password, create_user, list_users, UsernameTakenError
from editor_common.oauth import google_provider, github_provider, register_oauth_routes
from editor_common import session_tokens
from . import mailer
logging.basicConfig(level=logging.INFO)
logger=logging.getLogger(__name__)
if settings.admin_password=='novel-studio-change-me':
 logger.warning('ADMIN_PASSWORD is not set; using the insecure default. Set ADMIN_USERNAME/ADMIN_PASSWORD before exposing this service.')
app=FastAPI(title='Integrated Novel Editor (INE) API',version='0.5.0')
# Starlette wraps middleware in reverse of add order (last added = outermost),
# so AuthMiddleware is added first: CORS must stay outermost or a 401
# response never gets CORS headers and the browser reports an opaque network
# error instead of a readable 401.
app.add_middleware(PurposeMiddleware)
app.add_middleware(AuthMiddleware)
app.add_middleware(DynamicCORSMiddleware,allow_methods=['*'],allow_headers=['*'],allow_credentials=True)
def _oauth_get_or_create_user(email,name):
 # A fresh short-lived session, same reasoning as auth.py's _authenticate:
 # this runs from inside editor_common.oauth's own route handler, outside
 # the normal Depends(get_db) request graph.
 db=SessionLocal()
 try:
  return get_or_create_oauth_user(db,User,email,display_name=name)
 finally:
  db.close()
def _build_oauth_providers():
 # A provider only appears once BOTH its client_id and client_secret are
 # set — see config.py's comment. redirect_uri must exactly match what's
 # registered as the "Authorized redirect URI" in that provider's own app
 # settings (Google Cloud Console / GitHub OAuth Apps).
 providers={}
 if settings.google_client_id and settings.google_client_secret:
  providers['google']=google_provider(settings.google_client_id,settings.google_client_secret,redirect_uri=f'{settings.oauth_redirect_base_url}/auth/callback/google')
 if settings.github_client_id and settings.github_client_secret:
  providers['github']=github_provider(settings.github_client_id,settings.github_client_secret,redirect_uri=f'{settings.oauth_redirect_base_url}/auth/callback/github')
 return providers
OAUTH_PROVIDERS=_build_oauth_providers()
if OAUTH_PROVIDERS:
 register_oauth_routes(
  app,providers=OAUTH_PROVIDERS,session_secret=settings.session_secret,
  get_or_create_user=_oauth_get_or_create_user,session_max_age_seconds=30*24*3600,
  on_login_redirect=settings.oauth_login_redirect_url,
  secure_cookies=settings.oauth_login_redirect_url.startswith('https://'),
 )
_background_tasks=set() # strong refs so asyncio doesn't GC in-flight background tasks (autosync loop)
def chunks(e):
 s=e.content or ''; out=[]; start=0;i=0
 while start<len(s):
  t=s[start:start+1400];out.append({'id':e.id*100000+i,'project_id':e.project_id,'episode_id':e.id,'title':e.title,'source_type':'episode','text':t});i+=1;start+=1200
 return out
def _requeue_stale_auto_write_jobs(d):
 # On restart, re-queue any job that was running so resume_auto_write() can
 # restart it from current_episode instead of losing the work done so far.
 stale=d.scalars(select(AutoWriteJob).where(AutoWriteJob.status.in_(['queued','running','stopping']))).all()
 for job in stale:
  job.status='queued'; job.last_message='サーバー再起動後に続きから再開します…'
 if stale: d.commit()
 return list(stale)
def cleanup_stale_import_jobs(d):
 stale=d.scalars(select(ImportJob).where(ImportJob.status.in_(['queued','running']))).all()
 for job in stale:
  job.status='error'; job.last_message='サーバー再起動により中断されました。再度インポートしてください。'
 if stale: d.commit()
 return len(stale)
@app.on_event('startup')
async def resume_translations():
 # Translation jobs survive a restart: unfinished ones continue where they left off.
 try:
  n=translator.resume_unfinished()
  if n:logger.info('Resumed %s translation job(s) after restart',n)
 except Exception:
  logger.exception('Could not resume translation jobs')
@app.on_event('startup')
def init():
 # Schema is owned by Alembic migrations (see apps/api/alembic/); run
 # `alembic upgrade head` before starting the app. We only seed demo data
 # here, on top of whatever schema migrations have already applied.
 with SessionLocal() as d:
  # Multi-user login (see app/auth.py) checks a User table instead of a
  # single fixed ADMIN_USERNAME/ADMIN_PASSWORD pair — on a fresh database
  # with no accounts yet, create one from those settings so a new
  # deployment isn't locked out before anyone has run a user-management
  # command. No-op once at least one account exists.
  ensure_bootstrap_user(d,User,settings.admin_username,settings.admin_password)
  if not d.scalar(select(Project).limit(1)):
   p=Project(name='恐竜時代文明開拓記 DEMO',description='現代知識で恐竜時代に文明を築く',genre='SF / 文明開拓',rules='魔法なし。現代知識は実験と失敗を経て再現する。');d.add(p);d.flush()
   d.add_all([Character(project_id=p.id,name='田中',role='主人公',personality='慎重だが好奇心旺盛',speech_style='現代日本語',goal='文明を安全に発展させる'),Character(project_id=p.id,name='リナ',role='仲間',personality='行動派',speech_style='短く率直',goal='集落を守る')])
   d.add_all([WorldEntity(project_id=p.id,name='最初の集落',entity_type='location',description='森の近くの集落',location='大河東岸'),WorldEntity(project_id=p.id,name='鉄器',entity_type='technology',description='まだ存在しない重要技術',rules='鉱石→炉→燃料の順に確立')])
   d.add(Plot(project_id=p.id,title='文明開拓編',plot_type='main_arc',status='active',start_episode=1,end_episode=100,objective='安全な集落を作る',conflict='自然災害と恐竜'))
   d.add(Foreshadowing(project_id=p.id,title='地下の鉱脈',description='集落近くの岩場に金属資源がある',setup_episode=3))
   d.add_all([Episode(project_id=p.id,number=1,title='転移',summary='少年が恐竜時代で目を覚ます',content='少年は見知らぬ森で目を覚ました。遠くから巨大な咆哮が聞こえる。'),Episode(project_id=p.id,number=2,title='最初の火',summary='火を安定利用する',content='乾いた枝を集め、火を起こす方法を試した。何度も失敗した。'),Episode(project_id=p.id,number=3,title='最初の仲間',summary='集落と出会う',content='森を抜けると小さな集落が見えた。')]);d.commit()
  stale_auto_write=_requeue_stale_auto_write_jobs(d)
  stale_ids=[job.id for job in stale_auto_write]  # capture IDs before session closes
  cleanup_stale_import_jobs(d)
 _background_tasks.add(asyncio.create_task(file_sync.autosync_loop()))
 _background_tasks.add(asyncio.create_task(backup_mod.backup_loop()))
 # Restart auto-write jobs that were running when the server went down.
 for job_id in stale_ids:
  task=asyncio.create_task(run_job(job_id))
  auto_write_running[job_id]=task
 if stale_ids:logger.info('Resumed %s auto-write job(s) after restart',len(stale_ids))
@app.get('/api/v1/health')
def health():return {'status':'ok','version':'0.5.0','features':['continuity-checker','character-state-auto-update','story-digital-twin'],'oauth_providers':list(OAUTH_PROVIDERS.keys())}
@app.get('/api/v1/llm/queue')
def llm_queue():return {'entries':llm_queue_snapshot(),'max_concurrency':settings.ollama_max_concurrency}
@app.get('/api/v1/me')
def me(request:Request,db:Session=Depends(get_db)):
 u=db.scalar(select(User).where(User.username==request.state.username))
 return {'username':request.state.username,'is_admin':bool(u and u.is_admin)}
@app.put('/api/v1/me/password')
def change_my_password(x:PasswordChangeRequest,request:Request,db:Session=Depends(get_db)):
 if authenticate_user(db,User,request.state.username,x.current_password) is None:
  raise HTTPException(400,'現在のパスワードが正しくありません')
 try:
  change_password(db,User,request.state.username,x.new_password)
 except ValueError as e:
  raise HTTPException(400,str(e))
 return {'detail':'パスワードを変更しました'}
def require_admin(request:Request,db:Session=Depends(get_db))->User:
 u=db.scalar(select(User).where(User.username==request.state.username))
 if u is None or not u.is_admin:raise HTTPException(403,'管理者のみ操作できます')
 return u
@app.get('/api/v1/users',response_model=list[UserOut])
def users_list(admin:User=Depends(require_admin),db:Session=Depends(get_db)):return list_users(db,User)
@app.post('/api/v1/users',response_model=UserOut)
def users_add(x:UserCreate,admin:User=Depends(require_admin),db:Session=Depends(get_db)):
 email=(x.email or '').strip().lower() or None
 if email and db.scalar(select(User).where(User.email==email)):
  raise HTTPException(409,'そのメールアドレスは既に使われています')
 try:
  u=create_user(db,User,x.username,x.password,is_admin=x.is_admin)
 except UsernameTakenError:
  raise HTTPException(409,'そのユーザー名は既に使われています')
 except ValueError as e:
  raise HTTPException(400,str(e))
 if email:
  u.email=email;db.commit();db.refresh(u)
 return u
# Public (see AuthMiddleware's public_path_prefixes=('/auth',)) — reachable
# without being logged in, since "I forgot my password" implies exactly that.
@app.post('/auth/forgot-password')
def forgot_password(x:ForgotPasswordRequest,db:Session=Depends(get_db)):
 email=x.email.strip().lower()
 user=db.scalar(select(User).where(User.email==email)) if email else None
 if user is not None and user.is_active:
  token=session_tokens.sign(settings.session_secret,{'uid':user.id,'purpose':'pwreset'},max_age_seconds=settings.password_reset_max_age_seconds)
  link=f'{settings.oauth_login_redirect_url}/reset-password?token={token}'
  mailer.send_email(user.email,'【Integrated Novel Editor】パスワード再設定',f'以下のリンクから新しいパスワードを設定してください（{settings.password_reset_max_age_seconds//60}分間有効）:\n\n{link}\n\n心当たりがない場合はこのメールを無視してください。')
 # Same response either way — an OAuth2-only or unknown email must not be
 # distinguishable from a real one that just got an email, or this becomes
 # an account-enumeration oracle.
 return {'detail':'If that email address is registered, a password-reset email has been sent.'}
@app.post('/auth/reset-password')
def reset_password(x:ResetPasswordRequest,db:Session=Depends(get_db)):
 payload=session_tokens.verify(settings.session_secret,x.token)
 if not payload or payload.get('purpose')!='pwreset':
  raise HTTPException(400,'This link is invalid or has expired. Please request a new password-reset email.')
 user=db.get(User,payload.get('uid'))
 if user is None or not user.is_active:
  raise HTTPException(400,'This link is invalid.')
 try:
  change_password(db,User,user.username,x.new_password)
 except ValueError as e:
  raise HTTPException(400,str(e))
 return {'detail':'Your password has been reset. Please sign in with the new password.'}
MAX_PAGE_SIZE=500
MAX_EPISODE_LIST=20000  # a work can be far longer than a page of other records
def clamp_limit(limit):return max(1,min(limit,MAX_PAGE_SIZE))
def crud_list(db,model,pid,limit=200,offset=0):return list(db.scalars(select(model).where(model.project_id==pid).order_by(model.id).limit(clamp_limit(limit)).offset(max(0,offset))).all())
def crud_get_or_404(db,model,oid,label):
 o=db.get(model,oid)
 if not o:raise HTTPException(404,f'{label} not found')
 return o
def crud_update(db,model,oid,x,label):
 o=crud_get_or_404(db,model,oid,label)
 for k,v in x.model_dump(exclude_unset=True).items():setattr(o,k,v)
 db.commit();db.refresh(o)
 return o
def crud_delete(db,model,oid,label):
 o=crud_get_or_404(db,model,oid,label)
 db.delete(o);db.commit()
@app.get('/api/v1/projects/episode-counts')
def project_episode_counts(db:Session=Depends(get_db)):
 # Episodes per project in a single query - what the dashboard cards need.
 # (Declared before /projects/{pid} routes so "episode-counts" is not read as an id.)
 from sqlalchemy import func
 rows=db.execute(select(Episode.project_id,func.count(Episode.id)).group_by(Episode.project_id)).all()
 return {'counts':{str(pid):n for pid,n in rows}}
@app.get('/api/v1/projects',response_model=list[ProjectOut])
def projects(limit:int=200,offset:int=0,db:Session=Depends(get_db)):return list(db.scalars(select(Project).order_by(Project.id.desc()).limit(clamp_limit(limit)).offset(max(0,offset))).all())
@app.get('/api/v1/projects/{pid}',response_model=ProjectOut)
def project(pid:int,db:Session=Depends(get_db)):
 p=db.get(Project,pid)
 if not p:raise HTTPException(404,'Project not found')
 return p
@app.post('/api/v1/projects',response_model=ProjectOut)
def project_add(x:ProjectCreate,db:Session=Depends(get_db)):p=Project(**x.model_dump());db.add(p);db.commit();db.refresh(p);return p
@app.put('/api/v1/projects/{pid}',response_model=ProjectOut)
def project_put(pid:int,x:ProjectUpdate,db:Session=Depends(get_db)):return crud_update(db,Project,pid,x,'Project')
def content_disposition(filename,ext):
 # filename=... must be latin-1 (the title is almost always non-ASCII
 # Japanese), so give ASCII-only clients a safe fallback name and encode
 # the real one as filename* per RFC 5987/6266.
 from urllib.parse import quote
 return f'attachment; filename="export.{ext}"; filename*=UTF-8\'\'{quote(filename)}.{ext}'
# Broad style-guide categories a user picks from before generating one (see
# SettingsPanel.tsx's category picker) — each maps to guidance appended to
# the generation prompt so the result actually fits the intended use case,
# rather than one generic "readable Japanese" style guide for everyone.
STYLE_GUIDE_CATEGORY_GUIDANCE={
 'translation':'この文書は複数の翻訳者が関わる翻訳文書・ローカライズ文書です。訳語・言い回しを翻訳者間で統一するための用語集的なルール、一貫した文体（です・ます調かである調か）、一貫した敬語レベルを特に重視してください。',
 'technical':'この文書はWebサイト・マニュアル・技術文書（テクニカルライティング）です。読者が迷わないよう、専門用語の扱い方の統一、簡潔で明確な表現、見出し・箇条書きなどレイアウトの一貫性を特に重視してください。',
 'academic':'この文書は学術論文・研究レポートです。引用の形式や文献リストの書き方は{detail}に統一し、客観的で厳密な文体、専門用語の正確な使用を特に重視してください。',
 'pr':'この文書は広報・ニュース・プレスリリースです。企業イメージや媒体としての信頼性を保つため、用字用語のルール（記者ハンドブック的な統一基準）と、簡潔かつ正確に事実を伝える文体を特に重視してください。',
}
@app.post('/api/v1/projects/{pid}/style-guide/generate',response_model=StyleGuideOut)
async def style_guide_generate(pid:int,x:StyleGuideGenerateRequest=StyleGuideGenerateRequest(),db:Session=Depends(get_db)):
 p=crud_get_or_404(db,Project,pid,'Project')
 eps=db.scalars(select(Episode).where(Episode.project_id==pid).order_by(Episode.number)).all()
 sample='\n\n'.join(e.content for e in eps[:5] if e.content).strip()[:6000]
 guidance=STYLE_GUIDE_CATEGORY_GUIDANCE.get(x.category,'')
 if guidance:guidance=guidance.format(detail=x.detail or 'APA形式')+'\n'
 prompt=f'''あなたは日本語の編集者です。以下は小説プロジェクト「{p.name}」の既存本文サンプルです。この文章の文体・表記に沿ったスタイルガイドを、次の観点を含めて箇条書きで作成してください：文体（である調/ですます調）、語彙・言い回しの傾向、句読点の使い方、表記ゆれ（漢字/ひらがな/カタカナの使い分けなど）、避けるべき表現。
{guidance}スタイルガイド本文のみを出力し、前置きや締めの言葉は不要です。

本文サンプル:
{sample or "（まだ本文がありません。一般的で読みやすい日本語のスタイルガイドを提案してください。）"}'''
 try:t,m=await generate(prompt)
 except Exception as ex:raise HTTPException(503,f'Ollama error: {ex}')
 return StyleGuideOut(style_guide=t.strip())
def _proofread_prompt(style_guide,content):
 return f'''あなたは日本語の校正者です。以下のスタイルガイドに従って本文を校正し、修正すべき箇所だけを列挙してください。

スタイルガイド:
{style_guide}

本文:
{content}

出力は必ず次のJSON配列のみとし、他の説明文は一切含めないでください。修正不要なら空配列 [] を返してください。
[{{"original": "本文中に完全一致する修正対象の原文", "suggested": "修正後の文字列", "reason": "修正理由（簡潔に）"}}]'''
def _parse_proofread_diffs(t,content):
 match=re.search(r'\[.*\]',t,re.DOTALL)
 try:raw=json.loads(match.group(0) if match else t)
 except Exception:raw=[]
 return [{'original':d.get('original',''),'suggested':d.get('suggested',''),'reason':d.get('reason','')}
         for d in raw if isinstance(d,dict) and d.get('original') and d.get('original') in content]
def _proofread_setup(eid,x,db):
 e=crud_get_or_404(db,Episode,eid,'Episode')
 p=db.get(Project,e.project_id)
 if not (p.style_guide or '').strip():raise HTTPException(400,'スタイルガイドが設定されていません。先に「スタイルガイド生成」で作成してください。')
 content=x.content if x.content is not None else e.content
 return e,p,content
@app.post('/api/v1/episodes/{eid}/proofread',response_model=ProofreadResult)
async def episode_proofread(eid:int,x:ProofreadRequest=ProofreadRequest(),db:Session=Depends(get_db)):
 e,p,content=_proofread_setup(eid,x,db)
 try:t,m=await generate(_proofread_prompt(p.style_guide,content))
 except Exception as ex:raise HTTPException(503,f'Ollama error: {ex}')
 return ProofreadResult(diffs=[ProofreadDiff(**d) for d in _parse_proofread_diffs(t,content)])
@app.post('/api/v1/episodes/{eid}/proofread/stream')
async def episode_proofread_stream(eid:int,x:ProofreadRequest=ProofreadRequest(),db:Session=Depends(get_db)):
 # Proofreading a full episode can take long enough for a slow local LLM
 # that a single buffered request sits idle past an intermediate proxy's
 # timeout (observed: Cloudflare Tunnel returning a 504 well before the
 # model finished) — streaming keeps bytes flowing throughout generation
 # so nothing in the path ever sees a silent, timeout-worthy gap. The
 # final event additionally carries the parsed, filtered `diffs`, so the
 # client never has to parse JSON out of accumulated deltas itself.
 e,p,content=_proofread_setup(eid,x,db)
 prompt=_proofread_prompt(p.style_guide,content)
 async def gen():
  text=''
  try:
   async for event in generate_stream(prompt):
    if event.get('delta'):
     text+=event['delta']
     yield f'data: {json.dumps({"delta":event["delta"]},ensure_ascii=False)}\n\n'
    if event.get('done'):
     yield f'data: {json.dumps({"done":True,"diffs":_parse_proofread_diffs(text,content)},ensure_ascii=False)}\n\n'
  except Exception as ex:
   yield f'data: {json.dumps({"error":f"Ollama error: {ex}"},ensure_ascii=False)}\n\n'
 return StreamingResponse(gen(),media_type='text/event-stream',headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no'})
def _translate_job_out(job):
 pct=round(job['processed_episodes']/job['total_episodes']*100,1) if job['total_episodes'] else 0.0
 return TranslateJobOut(**job,progress_percent=pct)
@app.post('/api/v1/projects/{pid}/translate',response_model=TranslateJobOut)
async def project_translate(pid:int,x:TranslateRequest,db:Session=Depends(get_db)):
 # Translates every episode into a NEW project in the background (a full
 # novel takes far longer than a request should stay open); poll the job.
 crud_get_or_404(db,Project,pid,'Project')
 if x.language not in translator.LANGUAGES:raise HTTPException(400,'unsupported language: '+', '.join(translator.LANGUAGES))
 busy=translator.active_job_for(pid,x.language)
 if busy:return _translate_job_out(busy) # already being translated into this language: show that job, do not start a second
 job=translator.new_job(pid,x.language)
 translator.running[job['id']]=asyncio.create_task(translator.run_translation(job))
 return _translate_job_out(job)
@app.post('/api/v1/projects/{pid}/translate-all',response_model=TranslateAllJobOut)
async def project_translate_all(pid:int,db:Session=Depends(get_db)):
 # Every other language, one after another, as a single server-side job.
 p=crud_get_or_404(db,Project,pid,'Project')
 for j in translator.all_jobs.values():
  if j['source_project_id']==pid and j['status'] in ('queued','running'):return j
 langs=[c for c in translator.CORE_LANGUAGES if c!=(p.language or 'ja')]
 job=translator.new_all_job(pid,langs)
 llm_set_project(pid)
 translator.all_running[job['id']]=asyncio.create_task(translator.run_all(job))
 return job
@app.get('/api/v1/translate-all-jobs/{job_id}',response_model=TranslateAllJobOut)
def translate_all_job_get(job_id:int):
 job=translator.all_jobs.get(job_id)
 if not job:raise HTTPException(404,'Translate-all job not found')
 return job
@app.get('/api/v1/projects/{pid}/translate-all',response_model=TranslateAllJobOut|None)
def translate_all_active(pid:int,db:Session=Depends(get_db)):
 # The latest all-language translation for this work (so the screen can pick it
 # up again after the user logged out and back in).
 crud_get_or_404(db,Project,pid,'Project')
 js=[j for j in translator.all_jobs.values() if j['source_project_id']==pid]
 return max(js,key=lambda j:j['id']) if js else None
@app.get('/api/v1/background-jobs')
def background_jobs(db:Session=Depends(get_db)):
 # Everything still running on the server, for the dashboard: these keep going
 # whether or not anyone is logged in.
 names={p.id:p.name for p in db.scalars(select(Project)).all()}
 out=[]
 def add(kind,label,pid,status,message,done=None,total=None,jid=None):
  out.append({'kind':kind,'id':jid,'label':label,'project_id':pid,'project_name':names.get(pid),'status':status,'message':message,'done':done,'total':total})
 for j in db.scalars(select(AutoWriteJob).where(AutoWriteJob.status.in_(['queued','running','stopping']))).all():
  add('autowrite','自動執筆',j.project_id,j.status,j.last_message,max(0,j.current_episode-j.start_episode),j.end_episode-j.start_episode+1,j.id)
 for j in db.scalars(select(ImportJob).where(ImportJob.status.in_(['queued','running']))).all():
  add('import','インポート',j.project_id,j.status,j.last_message,j.processed_episodes,j.total_episodes,j.id)
 for j in translator.all_jobs.values():
  if j['status'] in ('queued','running'):add('translate_all','全翻訳',j['source_project_id'],j['status'],j['last_message'],j['done_languages'],j['total_languages'],j['id'])
 for j in translator.jobs.values():
  if j['status'] in ('queued','running'):add('translate','翻訳',j['source_project_id'],j['status'],j['last_message'],j['processed_episodes'],j['total_episodes'],j['id'])
 for b in cover_mod.batches.values():
  if b['status'] in ('queued','running'):add('cover_batch','複数画像作成',b['project_id'],b['status'],b['last_message'],b['done']+b['failed'],b['total'],b['id'])
 for j in cover_mod.jobs.values():
  if j['status'] in ('queued','running'):add('cover','表紙画像生成',j['project_id'],j['status'],j['last_message'],None,None,j['id'])
 return {'jobs':out}
@app.get('/api/v1/projects/{pid}/translate-jobs',response_model=list[TranslateJobOut])
def translate_jobs_for_project(pid:int,db:Session=Depends(get_db)):
 # Recent single-language translations of this work (newest first), so the screen
 # can pick a running one up again after logging back in.
 crud_get_or_404(db,Project,pid,'Project')
 js=sorted((j for j in translator.jobs.values() if j['source_project_id']==pid),key=lambda j:-j['id'])[:10]
 return [_translate_job_out(j) for j in js]
@app.get('/api/v1/translate-jobs/{job_id}',response_model=TranslateJobOut)
def translate_job_get(job_id:int):
 job=translator.jobs.get(job_id)
 if not job:raise HTTPException(404,'Translate job not found')
 return _translate_job_out(job)
@app.post('/api/v1/episodes/{eid}/retranslate',response_model=RetranslateJobOut)
async def episode_retranslate(eid:int,db:Session=Depends(get_db)):
 ep=crud_get_or_404(db,Episode,eid,'Episode')
 dst=db.get(Project,ep.project_id)
 if not dst or not dst.source_project_id:raise HTTPException(400,'このエピソードは翻訳作品ではありません')
 for j in translator.retranslate_jobs.values():
  if j['episode_id']==eid and j['status'] in ('queued','running'):
   t=translator.retranslate_running.get(j['id'])
   if t and not t.done():return j
 job=translator.new_retranslate_job(eid)
 translator.retranslate_running[job['id']]=asyncio.create_task(translator.run_retranslation(job))
 return job
@app.get('/api/v1/retranslate-jobs/{job_id}',response_model=RetranslateJobOut)
def retranslate_job_get(job_id:int):
 job=translator.retranslate_jobs.get(job_id)
 if not job:raise HTTPException(404,'Retranslate job not found')
 return job
MAX_KEYWORDS=7
def _publishing_path(p):
 d=file_sync.project_dir(p);d.mkdir(parents=True,exist_ok=True)
 return d/'publishing.json'
def _publishing_out(p):
 # Title and author live on the project itself; the rest of the sales-page
 # details are kept in a file beside the episode files (on disk, and in the git
 # mirror if one is configured). The blurb falls back to the synopsis.
 meta={}
 f=_publishing_path(p)
 if f.exists():
  try:meta=json.loads(f.read_text(encoding='utf-8'))
  except ValueError:meta={}
 return PublishingIO(title=p.name,subtitle=meta.get('subtitle',''),author=p.author or '',description=meta.get('description') or p.description or '',keywords=meta.get('keywords') or [],category=meta.get('category',''),adult=bool(meta.get('adult')),age_min=str(meta.get('age_min','')),age_max=str(meta.get('age_max','')))
@app.get('/api/v1/projects/{pid}/publishing',response_model=PublishingIO)
def publishing_get(pid:int,db:Session=Depends(get_db)):
 return _publishing_out(crud_get_or_404(db,Project,pid,'Project'))
@app.put('/api/v1/projects/{pid}/publishing',response_model=PublishingIO)
def publishing_put(pid:int,x:PublishingIO,db:Session=Depends(get_db)):
 p=crud_get_or_404(db,Project,pid,'Project')
 kws=[k.strip() for k in x.keywords if k and k.strip()]
 if not x.title.strip():raise HTTPException(400,'タイトルを入力してください')
 if len(kws)>MAX_KEYWORDS:raise HTTPException(400,f'キーワードは最大{MAX_KEYWORDS}つまでです')
 if any(len(k)>50 for k in kws):raise HTTPException(400,'キーワードは1つあたり50文字までです')
 if len(x.description)>4000:raise HTTPException(400,'内容紹介文は4000文字までです')
 p.name=x.title.strip();p.author=x.author.strip();db.commit();db.refresh(p)
 _publishing_path(p).write_text(json.dumps({'subtitle':x.subtitle.strip(),'description':x.description,'keywords':kws,'category':x.category.strip(),'adult':x.adult,'age_min':x.age_min.strip(),'age_max':x.age_max.strip()},ensure_ascii=False,indent=2),encoding='utf-8')
 return _publishing_out(p)
def _digest_meta_path(p):
 d=file_sync.project_dir(p);d.mkdir(parents=True,exist_ok=True)
 return d/'digest.json'
def _save_digest_meta(src,digest,source_count,source_chars,source_numbers):
 # Written next to the source project's episode files (so it is on disk, and in
 # the git mirror if one is configured). Only which project is the digest and
 # what it was cut from is stored; its text and title are read live, so
 # anything the user edits in the digest shows up here too.
 _digest_meta_path(src).write_text(json.dumps({'digest_project_id':digest.id,'source_episode_count':source_count,'source_chars':source_chars,'source_numbers':source_numbers},ensure_ascii=False,indent=2),encoding='utf-8')
@app.get('/api/v1/projects/{pid}/digest',response_model=DigestResult|None)
def project_digest_get(pid:int,db:Session=Depends(get_db)):
 p=crud_get_or_404(db,Project,pid,'Project')
 f=_digest_meta_path(p)
 if not f.exists():return None
 try:meta=json.loads(f.read_text(encoding='utf-8'))
 except ValueError:return None
 d=db.get(Project,meta.get('digest_project_id'))
 if not d:return None
 eps=db.scalars(select(Episode).where(Episode.project_id==d.id).order_by(Episode.number)).all()
 return DigestResult(project=d,source_episode_count=meta.get('source_episode_count',0),episode_count=len(eps),source_chars=meta.get('source_chars',0),chars=sum(len(e.content or '') for e in eps),source_numbers=meta.get('source_numbers',[]))
@app.post('/api/v1/projects/{pid}/digest',response_model=DigestResult)
def project_digest(pid:int,x:DigestRequest=DigestRequest(),db:Session=Depends(get_db)):
 # 総集編: a new, independent project holding only the climax episodes
 # (renumbered from 1), so the original is never touched and the digest
 # can be edited/exported like any other work.
 if not 0.05<=x.ratio<=1:raise HTTPException(400,'ratio must be between 0.05 and 1')
 p=crud_get_or_404(db,Project,pid,'Project')
 eps=db.scalars(select(Episode).where(Episode.project_id==pid).order_by(Episode.number)).all()
 if not any((e.content or '').strip() for e in eps):raise HTTPException(400,'本文のあるエピソードがありません')
 plots=db.scalars(select(Plot).where(Plot.project_id==pid)).all()
 fores=db.scalars(select(Foreshadowing).where(Foreshadowing.project_id==pid)).all()
 chosen=digest_mod.select_climax(eps,plots,fores,x.ratio)
 d=Project(name=x.name.strip() or f'{p.name} 総集編',description=p.description,genre=p.genre,rules=p.rules,episode_goal=len(chosen),style_guide=p.style_guide,language=p.language,author=p.author,source_project_id=p.id)
 db.add(d);db.flush()
 for c in db.scalars(select(Character).where(Character.project_id==pid)).all():
  db.add(Character(project_id=d.id,name=c.name,role=c.role,personality=c.personality,speech_style=c.speech_style,goal=c.goal,status=c.status,description=c.description))
 for w in db.scalars(select(WorldEntity).where(WorldEntity.project_id==pid)).all():
  db.add(WorldEntity(project_id=d.id,name=w.name,entity_type=w.entity_type,description=w.description,rules=w.rules,location=w.location,era=w.era))
 new_eps=[]
 for i,e in enumerate(chosen,start=1):
  ne=Episode(project_id=d.id,number=i,title=e.title,summary=e.summary,chapter=e.chapter or '',content=e.content or '');db.add(ne);new_eps.append(ne)
 db.commit();db.refresh(d)
 for ne in new_eps:file_sync.write_episode_file(d,ne)
 _save_digest_meta(p,d,len(eps),sum(len(e.content or '') for e in eps),[e.number for e in chosen])
 return DigestResult(project=d,source_episode_count=len(eps),episode_count=len(chosen),source_chars=sum(len(e.content or '') for e in eps),chars=sum(len(e.content or '') for e in chosen),source_numbers=[e.number for e in chosen])
@app.get('/api/v1/cover/styles',response_model=CoverStylesOut)
def cover_styles():
 try:return cover_mod.list_styles()
 except cover_mod.CoverError as ex:raise HTTPException(500,str(ex))
@app.post('/api/v1/cover/test-comfyui')
async def cover_test_comfyui(x:dict=Body(default={})):
 return await cover_mod.test_comfyui(str(x.get('url') or '').strip(),str(x.get('checkpoint') or '').strip())
@app.get('/api/v1/cover/config')
def cover_config_get():
 try:return cover_mod.editable_config()
 except cover_mod.CoverError as ex:raise HTTPException(500,str(ex))
@app.put('/api/v1/cover/config')
def cover_config_put(x:dict=Body(...),admin:User=Depends(require_admin)):
 try:return cover_mod.save_editable_config(x)
 except cover_mod.CoverError as ex:raise HTTPException(400,str(ex))
@app.get('/api/v1/projects/{pid}/cover/state',response_model=CoverStateOut)
def cover_state_get(pid:int,db:Session=Depends(get_db)):
 crud_get_or_404(db,Project,pid,'Project')
 try:return cover_mod.load_state(pid)
 except cover_mod.CoverError as ex:raise HTTPException(500,str(ex))
@app.put('/api/v1/projects/{pid}/cover/state',response_model=CoverStateOut)
def cover_state_put(pid:int,x:CoverStateIn,db:Session=Depends(get_db)):
 crud_get_or_404(db,Project,pid,'Project')
 try:return cover_mod.save_state(pid,**x.model_dump())
 except cover_mod.CoverError as ex:raise HTTPException(500,str(ex))
@app.post('/api/v1/projects/{pid}/cover/prompt',response_model=CoverPromptOut)
async def cover_prompt(pid:int,x:CoverPromptRequest=CoverPromptRequest(),db:Session=Depends(get_db)):
 p=crud_get_or_404(db,Project,pid,'Project')
 eps=db.scalars(select(Episode).where(Episode.project_id==pid).order_by(Episode.number)).all()
 chars=db.scalars(select(Character).where(Character.project_id==pid)).all()
 try:prompt=await cover_mod.build_prompt(p,eps,chars,x.style,x.custom_style)
 except cover_mod.CoverError as ex:raise HTTPException(500,str(ex))
 cover_mod.save_state(pid,prompt=prompt,style=x.style or None,custom_style=x.custom_style)
 return CoverPromptOut(prompt=prompt)
@app.post('/api/v1/projects/{pid}/cover/generate',response_model=CoverJobOut)
async def cover_generate(pid:int,x:CoverGenerateRequest,request:Request,db:Session=Depends(get_db)):
 crud_get_or_404(db,Project,pid,'Project')
 if x.provider not in cover_mod.PROVIDERS:raise HTTPException(400,'provider must be one of: '+', '.join(cover_mod.PROVIDERS))
 if not x.prompt.strip():raise HTTPException(400,'prompt is required')
 p=db.get(Project,pid)
 job=cover_mod.new_job(pid,x.provider,x.prompt.strip(),x.style,x.custom_style,overlay=x.overlay,title=p.name,author=(p.author or '').strip() or getattr(request.state,'username','') or '')
 cover_mod.save_state(pid,prompt=x.prompt.strip(),style=x.style or None,custom_style=x.custom_style,provider=x.provider,overlay=x.overlay)
 cover_mod.running[job['id']]=asyncio.create_task(cover_mod.run_cover_job(job))
 return job
@app.post('/api/v1/projects/{pid}/cover/batch',response_model=CoverBatchOut)
async def cover_batch(pid:int,x:CoverBatchRequest,request:Request,db:Session=Depends(get_db)):
 # Many images in one go (see cover.BATCH_PLAN): one prompt per look, then each
 # look's images in turn, as a single background job.
 p=crud_get_or_404(db,Project,pid,'Project')
 if x.provider not in cover_mod.PROVIDERS:raise HTTPException(400,'provider must be one of: '+', '.join(cover_mod.PROVIDERS))
 if any(b['project_id']==pid and b['status'] in ('queued','running') for b in cover_mod.batches.values()):raise HTTPException(409,'このプロジェクトでは複数画像の生成がすでに実行中です')
 eps=db.scalars(select(Episode).where(Episode.project_id==pid).order_by(Episode.number)).all()
 chars=db.scalars(select(Character).where(Character.project_id==pid)).all()
 async def make_prompt(style):return await cover_mod.build_prompt(p,eps,chars,style,'')
 batch=cover_mod.new_batch(pid,x.provider,cover_mod.BATCH_PLAN,x.overlay,p.name,(p.author or '').strip() or getattr(request.state,'username','') or '')
 llm_set_project(pid)
 cover_mod.batch_tasks[batch['id']]=asyncio.create_task(cover_mod.run_batch(batch,make_prompt))
 return batch
@app.get('/api/v1/cover-batches/{batch_id}',response_model=CoverBatchOut)
def cover_batch_get(batch_id:int):
 b=cover_mod.batches.get(batch_id)
 if not b:raise HTTPException(404,'Cover batch not found')
 return b
@app.get('/api/v1/cover-jobs/{job_id}',response_model=CoverJobOut)
def cover_job_get(job_id:int):
 job=cover_mod.jobs.get(job_id)
 if not job:raise HTTPException(404,'Cover job not found')
 return job
@app.get('/api/v1/projects/{pid}/covers',response_model=list[CoverImageOut])
def covers_list(pid:int,db:Session=Depends(get_db)):
 crud_get_or_404(db,Project,pid,'Project')
 return cover_mod.list_covers(pid)
@app.get('/api/v1/projects/{pid}/covers/{filename}')
def cover_file(pid:int,filename:str,db:Session=Depends(get_db)):
 crud_get_or_404(db,Project,pid,'Project')
 if not cover_mod.SAFE_NAME.match(filename):raise HTTPException(400,'invalid filename')
 f=cover_mod.covers_dir(pid)/filename
 if not f.exists():raise HTTPException(404,'Cover not found')
 return Response(f.read_bytes(),media_type={'.png':'image/png','.webp':'image/webp'}.get(f.suffix.lower(),'image/jpeg'))
@app.put('/api/v1/projects/{pid}/cover',response_model=list[CoverImageOut])
def cover_select(pid:int,x:CoverSelectRequest,db:Session=Depends(get_db)):
 crud_get_or_404(db,Project,pid,'Project')
 try:cover_mod.select_cover(pid,x.filename)
 except FileNotFoundError:raise HTTPException(404,'Cover not found')
 return cover_mod.list_covers(pid)
@app.delete('/api/v1/projects/{pid}/covers/{filename}',response_model=list[CoverImageOut])
def cover_delete(pid:int,filename:str,db:Session=Depends(get_db)):
 crud_get_or_404(db,Project,pid,'Project')
 try:cover_mod.delete_cover(pid,filename)
 except FileNotFoundError:raise HTTPException(404,'Cover not found')
 return cover_mod.list_covers(pid)
@app.get('/api/v1/projects/{pid}/export')
def project_export(pid:int,format:str='txt',db:Session=Depends(get_db)):
 p=crud_get_or_404(db,Project,pid,'Project')
 eps=db.scalars(select(Episode).where(Episode.project_id==pid).order_by(Episode.number)).all()
 name=p.name or f'project-{pid}'
 if format=='txt':
  return Response(export_mod.build_text(p,eps),media_type='text/plain; charset=utf-8',headers={'Content-Disposition':content_disposition(name,'txt')})
 if format=='md':
  return Response(export_mod.build_markdown(p,eps),media_type='text/markdown; charset=utf-8',headers={'Content-Disposition':content_disposition(name,'md')})
 if format=='epub':
  return Response(export_mod.build_epub(p,eps,cover_mod.selected_cover(pid)),media_type='application/epub+zip',headers={'Content-Disposition':content_disposition(name,'epub')})
 if format=='docx':
  return Response(export_mod.build_docx(p,eps),media_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',headers={'Content-Disposition':content_disposition(name,'docx')})
 if format=='kdp':
  ai=_kdp_ai_hints(db,p)
  pub=_publishing_out(p).model_dump()
  return Response(export_mod.build_kdp_package(p,eps,cover_mod.selected_cover(pid),pub,ai),media_type='application/zip',headers={'Content-Disposition':content_disposition(name+'_kdp','zip')})
 if format=='json':
  return Response(json.dumps(_project_dump(db,p),ensure_ascii=False,indent=1,default=str),media_type='application/json',headers={'Content-Disposition':content_disposition(name,'json')})
 raise HTTPException(400,'format must be one of: txt, md, epub, docx, kdp, json')
@app.post('/api/v1/projects/{pid}/ai-entities')
async def ai_entities(pid:int,x:AiEntitiesRequest,db:Session=Depends(get_db)):
 # The AI proposes up to `count` new rows for one of the story-knowledge
 # tables; rows already present (by name/title) are skipped.
 from . import ai_entities as ae
 p=crud_get_or_404(db,Project,pid,'Project')
 if x.kind not in ae.KINDS:raise HTTPException(400,'kind must be one of: '+', '.join(ae.KINDS))
 try:rows=await ae.add_ai_rows(db,p,x.kind,max(1,min(x.count,30)))
 except Exception as ex:raise HTTPException(503,f'Ollama error: {ex}')
 return {'created':len(rows),'items':[{c.name:getattr(r,c.name) for c in r.__table__.columns} for r in rows]}
def _kdp_ai_hints(db,p):
 # What the app's own records say about AI use, as a DRAFT for KDP's disclosure
 # question (the author must confirm; AI-generated = AI made it, even if edited).
 wrote=db.scalar(select(AutoWriteJob.id).where(AutoWriteJob.project_id==p.id)) is not None
 translated=p.source_project_id is not None and db.get(Project,p.source_project_id) is not None and db.get(Project,p.source_project_id).language!=p.language
 cov=cover_mod.selected_name(p.id)
 prov=(cover_mod._meta(p.id,cov).get('provider') if cov else None)
 return {
  'text':'AI生成の可能性あり（自動執筆を使用した記録があります）→ 実際の制作方法に合わせて申告' if wrote else 'このアプリでは自動執筆の記録なし → 手書き・AI支援のみなら申告不要（AIが書いた本文があるなら申告）',
  'images':f'AI生成（表紙は {prov} で生成した画像）→ 申告が必要' if prov else ('表紙未選択、または手動で用意した画像 → AI生成画像ならば申告' if cov else '表紙が未選択'),
  'translation':'AI生成（このアプリのAI翻訳で作成）→ 申告が必要' if translated else 'このアプリの翻訳作品ではありません → AI翻訳を使ったなら申告',
 }
PUBLISH_TARGET_TEXT=('name','method','languages','languageSetting','translation','caution')
PUBLISH_TARGET_URLS=('officialUrl','postUrl','helpUrl')
def _publish_targets_path():
 d=file_sync.storage_root();d.mkdir(parents=True,exist_ok=True)
 return d/'publish_targets.json'
@app.get('/api/v1/publish-targets')
def publish_targets_get():
 # The posting destinations shown on the work home. null = never edited (the
 # screen then shows its built-in list).
 f=_publish_targets_path()
 if not f.exists():return {'targets':None}
 try:return {'targets':json.loads(f.read_text(encoding='utf-8'))}
 except ValueError:return {'targets':None}
@app.put('/api/v1/publish-targets')
def publish_targets_put(x:dict=Body(...),admin:User=Depends(require_admin)):
 items=x.get('targets')
 if items is None:
  _publish_targets_path().unlink(missing_ok=True)  # back to the built-in list
  return {'targets':None}
 if not isinstance(items,list) or len(items)>50:raise HTTPException(400,'targets must be a list of at most 50 items')
 out=[]
 for it in items:
  if not isinstance(it,dict):raise HTTPException(400,'invalid target')
  t={k:str(it.get(k) or '').strip()[:2000] for k in PUBLISH_TARGET_TEXT+PUBLISH_TARGET_URLS}
  if not t['name']:raise HTTPException(400,'投稿先の名前を入力してください')
  for k in PUBLISH_TARGET_URLS:
   if t[k] and not re.match(r'^https?://',t[k],re.I):raise HTTPException(400,f'URLは http:// または https:// で始めてください: {t[k][:60]}')
  out.append(t)
 _publish_targets_path().write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf-8')
 return {'targets':out}
@app.post('/api/v1/background-jobs/cancel')
async def background_job_cancel(x:dict=Body(...),db:Session=Depends(get_db)):
 # Cancel one running server-side job: {kind, id}. Work already done is kept.
 kind,jid=x.get('kind'),x.get('id')
 if not isinstance(jid,int):raise HTTPException(400,'id is required')
 if kind=='autowrite':
  job=crud_get_or_404(db,AutoWriteJob,jid,'Auto-write job')
  if job.status in ('queued','running'):job.status='stopping';job.last_message='停止要求を受け付けました';db.commit()
  return {'ok':True}
 if kind=='translate':
  job=translator.jobs.get(jid)
  if not job or job['status'] not in ('queued','running'):raise HTTPException(404,'実行中の処理が見つかりません（すでに終了している可能性があります）')
  job['stopping']=True;return {'ok':True}
 if kind=='translate_all':
  all_job=translator.all_jobs.get(jid)
  if not all_job or all_job['status'] not in ('queued','running'):raise HTTPException(404,'実行中の処理が見つかりません（すでに終了している可能性があります）')
  all_job['stopping']=True
  for j in translator.jobs.values():
   if j['source_project_id']==all_job['source_project_id'] and j['status'] in ('queued','running'):j['stopping']=True
  return {'ok':True}
 tasks={'import':import_running,'cover_batch':cover_mod.batch_tasks,'cover':cover_mod.running}
 if kind not in tasks:raise HTTPException(400,'unknown kind')
 task=tasks[kind].get(jid)
 if task is None or task.done():raise HTTPException(404,'実行中の処理が見つかりません（すでに終了している可能性があります）')
 task.cancel()
 try:await task
 except BaseException:pass  # the job records its own 'cancelled' state
 return {'ok':True}
def _project_tables():
 from .db import Base
 return [t for t in Base.metadata.sorted_tables if 'project_id' in t.c and t.name!='projects']
def _project_dump(db,p):
 # Everything stored for the work (every table that hangs off a project), so a
 # deleted work can be reconstructed from the file. Vector indexes are derived
 # data and are not included.
 tables={}
 for t in _project_tables():
  tables[t.name]=[dict(r._mapping) for r in db.execute(t.select().where(t.c.project_id==p.id))]
 proj={c.name:getattr(p,c.name) for c in Project.__table__.columns}
 return {'format':'ine-project-backup','version':1,'project':proj,'publishing':_publishing_out(p).model_dump(),'tables':tables}
@app.delete('/api/v1/projects/{pid}',status_code=204)
def project_delete(pid:int,db:Session=Depends(get_db)):
 p=crud_get_or_404(db,Project,pid,'Project')
 kids=db.scalars(select(Project).where(Project.source_project_id==pid)).all()
 if kids:raise HTTPException(409,'子作品（翻訳・総集編）が残っています。先に子作品をすべて削除してください: '+'、'.join(k.name for k in kids))
 for t in reversed(_project_tables()):  # explicit: SQLite does not enforce ON DELETE CASCADE
  db.execute(t.delete().where(t.c.project_id==pid))
 import shutil
 dirs=[file_sync.project_dir(p),cover_mod.covers_dir(pid)]
 db.delete(p);db.commit()
 for d in dirs:shutil.rmtree(d,ignore_errors=True)

def _system_settings_out(db):
 row=db.get(RuntimeConfig,rc.SINGLETON_ID)
 cfg=rc.get_effective_config(db)
 def override(v):return bool(v)
 return SystemSettingsOut(
  database_url_masked=rc.mask_database_url(settings.database_url),
  qdrant_url=cfg.qdrant_url,qdrant_url_is_override=override(row.qdrant_url if row else None),
  ollama_url=cfg.ollama_url,ollama_url_is_override=override(row.ollama_url if row else None),
  ollama_model=cfg.ollama_model,ollama_model_is_override=override(row.ollama_model if row else None),
  ollama_embed_model=cfg.ollama_embed_model,ollama_embed_model_is_override=override(row.ollama_embed_model if row else None),
  controller_ollama_url=cfg.controller_ollama_url,controller_ollama_url_is_override=override(row.controller_ollama_url if row else None),
  controller_ollama_model=cfg.controller_ollama_model,controller_ollama_model_is_override=override(row.controller_ollama_model if row else None),
  translator_ollama_url=cfg.translator_ollama_url,translator_ollama_url_is_override=override(row.translator_ollama_url if row else None),
  translator_ollama_model=cfg.translator_ollama_model,translator_ollama_model_is_override=override(row.translator_ollama_model if row else None),
  translator_pool=cfg.translator_pool,
  cors_origins=','.join(rc.get_cors_origins()),
  # Return only whether a key is stored — never the key itself.
  ollama_api_key_is_set=bool(row.ollama_api_key if row else None),
  controller_ollama_api_key_is_set=bool(row.controller_ollama_api_key if row else None),
  updated_at=row.updated_at if row else None,
 )
@app.get('/api/v1/system-settings',response_model=SystemSettingsOut)
def system_settings_get(db:Session=Depends(get_db)):return _system_settings_out(db)
@app.put('/api/v1/system-settings',response_model=SystemSettingsOut)
def system_settings_put(x:SystemSettingsUpdate,db:Session=Depends(get_db)):
 row=db.get(RuntimeConfig,rc.SINGLETON_ID)
 if not row:
  row=RuntimeConfig(id=rc.SINGLETON_ID);db.add(row)
 for k,v in x.model_dump(exclude_unset=True).items():
  if k=='translator_pool':
   pool=rc.parse_pool(json.dumps(v or []))
   if len(pool)>8:raise HTTPException(400,'翻訳LLMは最大8台までです')
   for it in v or []:
    if str(it.get('url') or '').strip() and not re.match(r'^https?://',str(it['url']).strip(),re.I):raise HTTPException(400,'URLは http:// または https:// で始めてください')
   v=json.dumps(pool,ensure_ascii=False) if pool else None
  setattr(row,k,v or None)
 db.commit();db.refresh(row)
 return _system_settings_out(db)
@app.delete('/api/v1/system-settings/api-key',status_code=204)
def system_settings_clear_api_key(target:str,db:Session=Depends(get_db)):
 if target not in ('ollama','controller_ollama'):raise HTTPException(400,'target must be ollama or controller_ollama')
 row=db.get(RuntimeConfig,rc.SINGLETON_ID)
 if row:
  if target=='ollama':row.ollama_api_key=None
  else:row.controller_ollama_api_key=None
  db.commit()
@app.get('/api/v1/backups',response_model=BackupStatusOut)
def backups_status():
 return BackupStatusOut(
  enabled=settings.backup_enabled,interval_seconds=settings.backup_interval_seconds,
  retention_count=settings.backup_retention_count,backup_dir=settings.backup_dir,
  backups=[BackupListEntry(**b) for b in backup_mod.list_backups()],
 )
@app.post('/api/v1/backups/run',response_model=BackupResult)
def backups_run():
 return BackupResult(**backup_mod.run_backup())
@app.post('/api/v1/system-settings/test-connection',response_model=ConnectionTestResult)
def system_settings_test_connection(x:ConnectionTestRequest):
 if x.target=='database':
  ok,msg,ms=connection_test.test_database()
 elif x.target=='qdrant':
  if not x.url:raise HTTPException(400,'url is required')
  ok,msg,ms=connection_test.test_qdrant(x.url)
 elif x.target in ('ollama','controller_ollama','translator_ollama'):
  if not x.url:raise HTTPException(400,'url is required')
  ok,msg,ms=connection_test.test_ollama(x.url,x.model)
 else:
  raise HTTPException(400,f'unknown target: {x.target}')
 return ConnectionTestResult(ok=ok,message=msg,latency_ms=ms)
def _snippets(text,query,case_sensitive,max_snippets=3,context=24):
 hay=text if case_sensitive else text.lower()
 needle=query if case_sensitive else query.lower()
 out=[];start=0
 while len(out)<max_snippets:
  i=hay.find(needle,start)
  if i<0:break
  s=max(0,i-context);e=min(len(text),i+len(query)+context)
  out.append(('…' if s>0 else '')+text[s:e]+('…' if e<len(text) else ''))
  start=i+len(needle)
 return out
def _count(text,query,case_sensitive):
 return (text if case_sensitive else text.lower()).count(query if case_sensitive else query.lower())
@app.get('/api/v1/projects/{pid}/text-search',response_model=TextSearchResult)
def project_text_search(pid:int,query:str,case_sensitive:bool=True,db:Session=Depends(get_db)):
 if not query:return TextSearchResult(matches=[],total_matches=0)
 eps=list(db.scalars(select(Episode).where(Episode.project_id==pid).order_by(Episode.number)).all())
 matches=[]
 for e in eps:
  c=_count(e.content or '',query,case_sensitive)
  if c:matches.append(TextSearchMatch(episode_id=e.id,number=e.number,title=e.title,count=c,snippets=_snippets(e.content or '',query,case_sensitive)))
 return TextSearchResult(matches=matches,total_matches=sum(m.count for m in matches))
@app.post('/api/v1/projects/{pid}/text-replace',response_model=TextReplaceResult)
async def project_text_replace(pid:int,x:TextReplaceRequest,db:Session=Depends(get_db)):
 if not x.query:raise HTTPException(400,'query must not be empty')
 q=select(Episode).where(Episode.project_id==pid)
 if x.episode_ids is not None:q=q.where(Episode.id.in_(x.episode_ids))
 eps=list(db.scalars(q.order_by(Episode.number)).all())
 results=[]
 for e in eps:
  content=e.content or ''
  n=_count(content,x.query,x.case_sensitive)
  if not n:continue
  snapshot_revision(db,e)
  if x.case_sensitive:
   e.content=content.replace(x.query,x.replacement)
  else:
   e.content=re.sub(re.escape(x.query),lambda m:x.replacement,content,flags=re.IGNORECASE)
  db.commit();db.refresh(e)
  file_sync.write_episode_file(e.project,e)
  try:await index(chunks(e))
  except Exception:logger.exception('RAG indexing failed for episode %s after text-replace',e.id)
  results.append(TextReplaceEpisodeResult(episode_id=e.id,number=e.number,title=e.title,replaced_count=n))
 return TextReplaceResult(episodes=results,total_replaced=sum(r.replaced_count for r in results))
def _import_job_out(job):
 pct=round(job.processed_episodes/job.total_episodes*100,1) if job.total_episodes else 0.0
 return ImportJobOut(**{c.name:getattr(job,c.name) for c in ImportJob.__table__.columns},progress_percent=pct)
async def _decode_upload(f:UploadFile)->str:
 raw=await f.read()
 for enc in ('utf-8-sig','cp932'):
  try:return raw.decode(enc)
  except UnicodeDecodeError:continue
 raise HTTPException(400,'テキストファイルの文字コードを認識できませんでした（UTF-8 / Shift-JISのみ対応）。')
@app.post('/api/v1/import/novel',response_model=ImportJobOut)
async def import_novel(file:UploadFile=File(...),db:Session=Depends(get_db)):
 text=await _decode_upload(file)
 if not ni.is_novel_export(text) and not ni.is_draft_episodes(text):
  raise HTTPException(400,'なろう形式のエピソード区切りが見つかりませんでした。')
 job=ImportJob(mode='novel',source_filename=file.filename or '',status='queued',last_message='キューに追加しました')
 db.add(job);db.commit();db.refresh(job)
 task=asyncio.create_task(run_import_job(job.id,text))
 import_running[job.id]=task
 return _import_job_out(job)
@app.post('/api/v1/projects/{pid}/import/episodes',response_model=ImportJobOut)
async def import_episodes(pid:int,file:UploadFile=File(...),db:Session=Depends(get_db)):
 crud_get_or_404(db,Project,pid,'Project')
 text=await _decode_upload(file)
 if not ni.is_novel_export(text) and not ni.is_draft_episodes(text):
  raise HTTPException(400,'なろう形式のエピソード区切りが見つかりませんでした。')
 job=ImportJob(project_id=pid,mode='episodes',source_filename=file.filename or '',status='queued',last_message='キューに追加しました')
 db.add(job);db.commit();db.refresh(job)
 task=asyncio.create_task(run_import_job(job.id,text))
 import_running[job.id]=task
 return _import_job_out(job)
@app.get('/api/v1/import-jobs/{job_id}',response_model=ImportJobOut)
def import_job_get(job_id:int,db:Session=Depends(get_db)):
 job=crud_get_or_404(db,ImportJob,job_id,'Import job')
 return _import_job_out(job)
@app.get('/api/v1/projects/{pid}/import-jobs',response_model=list[ImportJobOut])
def import_jobs_for_project(pid:int,db:Session=Depends(get_db)):
 jobs=db.scalars(select(ImportJob).where(ImportJob.project_id==pid).order_by(ImportJob.id.desc()).limit(20)).all()
 return [_import_job_out(j) for j in jobs]
@app.get('/api/v1/projects/{pid}/episodes',response_model=list[EpisodeOut])
def episodes(pid:int,limit:int=MAX_EPISODE_LIST,offset:int=0,db:Session=Depends(get_db)):return list(db.scalars(select(Episode).where(Episode.project_id==pid).order_by(Episode.number).limit(max(1,min(limit,MAX_EPISODE_LIST))).offset(max(0,offset))).all())
@app.post('/api/v1/projects/{pid}/episodes',response_model=EpisodeOut)
def episode_add(pid:int,x:EpisodeCreate,db:Session=Depends(get_db)):
 e=Episode(project_id=pid,**x.model_dump());db.add(e);db.commit();db.refresh(e)
 file_sync.write_episode_file(e.project,e)
 return e
@app.put('/api/v1/episodes/{eid}',response_model=EpisodeSaveOut)
async def episode_put(eid:int,x:EpisodeUpdate,db:Session=Depends(get_db)):
 e=db.get(Episode,eid)
 if not e:raise HTTPException(404,'Episode not found')
 updates=x.model_dump(exclude_unset=True)
 if 'content' in updates and updates['content']!=e.content:snapshot_revision(db,e)
 for k,v in updates.items():setattr(e,k,v)
 db.commit();db.refresh(e)
 file_sync.write_episode_file(e.project,e)
 warnings=[]
 try:
  await index(chunks(e))
 except Exception:
  logger.exception('RAG indexing failed for episode %s',eid)
  warnings.append('RAG索引の更新に失敗しました。意味検索の結果が古いままの可能性があります。')
 try:
  await update_character_states(db,e.project_id,e)
 except Exception:
  logger.exception('Character-state auto-update failed for episode %s',eid)
  warnings.append('キャラクター状態の自動更新に失敗しました。AIサービスの状態を確認してください。')
 return EpisodeSaveOut(**EpisodeOut.model_validate(e).model_dump(),warnings=warnings)
@app.delete('/api/v1/episodes/{eid}',status_code=204)
def episode_delete(eid:int,db:Session=Depends(get_db)):
 e=crud_get_or_404(db,Episode,eid,'Episode')
 project=e.project
 file_sync.delete_episode_file(project,e)
 db.delete(e);db.commit()
def _renumber_episode(project,e,number):
 # episode files are named by number ("0004_<id>.md"): capture the old path before
 # changing the number, then drop it once the new file is written.
 old_path=file_sync.episode_file_path(project,e)
 e.number=number
 try:old_path.unlink(missing_ok=True)
 except OSError:logger.exception('Failed to remove stale episode file for episode %s',e.id)
@app.post('/api/v1/projects/{pid}/episodes/swap',response_model=EpisodeListResult)
def episodes_swap(pid:int,x:EpisodeSwapRequest,db:Session=Depends(get_db)):
 # Exchanges the positions (numbers) of two episodes of this work. The text stays with
 # its episode; only the order changes. Plot / foreshadowing / timeline entries keep the
 # episode NUMBERS they already had (they point at positions).
 project=crud_get_or_404(db,Project,pid,'Project')
 if x.episode_a==x.episode_b:raise HTTPException(400,'違う2つの話を指定してください')
 a,b=(db.get(Episode,i) for i in (x.episode_a,x.episode_b))
 if not a or not b or a.project_id!=pid or b.project_id!=pid:raise HTTPException(404,'Episode not found')
 na,nb=a.number,b.number
 _renumber_episode(project,a,nb);_renumber_episode(project,b,na)
 db.commit()
 for e in (a,b):
  db.refresh(e);file_sync.write_episode_file(project,e)
 return EpisodeListResult(episodes=db.scalars(select(Episode).where(Episode.project_id==pid).order_by(Episode.number,Episode.id)).all())
@app.post('/api/v1/projects/{pid}/episodes/insert',response_model=EpisodeListResult)
def episodes_insert(pid:int,x:EpisodeInsertRequest,db:Session=Depends(get_db)):
 # Inserts a new, empty episode right after episode number `after_number` (0 = at the very
 # start): the new one gets number after_number+1 and every episode from there on moves
 # one place later. Plot / foreshadowing / timeline references to those later episodes
 # move with them so they keep pointing at the same episodes.
 project=crud_get_or_404(db,Project,pid,'Project')
 pos=max(1,x.after_number+1)
 later=db.scalars(select(Episode).where(Episode.project_id==pid,Episode.number>=pos).order_by(Episode.number.desc(),Episode.id.desc())).all()
 for e in later:_renumber_episode(project,e,e.number+1)
 for pl in db.scalars(select(Plot).where(Plot.project_id==pid)).all():
  if pl.start_episode is not None and pl.start_episode>=pos:pl.start_episode+=1
  if pl.end_episode is not None and pl.end_episode>=pos:pl.end_episode+=1
 for fs in db.scalars(select(Foreshadowing).where(Foreshadowing.project_id==pid)).all():
  if fs.setup_episode is not None and fs.setup_episode>=pos:fs.setup_episode+=1
  if fs.payoff_episode is not None and fs.payoff_episode>=pos:fs.payoff_episode+=1
 for te in db.scalars(select(TimelineEvent).where(TimelineEvent.project_id==pid)).all():
  if te.episode_number>=pos:te.episode_number+=1
 new=Episode(project_id=pid,number=pos,title=x.title.strip() or f'第{pos}話',summary='',content='')
 db.add(new);db.commit();db.refresh(new)
 for e in later:
  db.refresh(e);file_sync.write_episode_file(project,e)
 file_sync.write_episode_file(project,new)
 return EpisodeListResult(episodes=db.scalars(select(Episode).where(Episode.project_id==pid).order_by(Episode.number,Episode.id)).all(),episode_id=new.id)
@app.post('/api/v1/projects/{pid}/episodes/bulk-delete',response_model=EpisodeBulkDeleteResult)
def episodes_bulk_delete(pid:int,x:EpisodeBulkDeleteRequest,db:Session=Depends(get_db)):
 # Deletes the given episodes, then closes any resulting gaps in the
 # remaining episodes' numbering (e.g. 1,2,4,5 -> 1,2,3,4) so removing
 # unwanted episodes doesn't leave the series with skipped episode numbers.
 project=crud_get_or_404(db,Project,pid,'Project')
 to_delete=db.scalars(select(Episode).where(Episode.project_id==pid,Episode.id.in_(x.episode_ids))).all()
 deleted_count=len(to_delete)
 for e in to_delete:
  file_sync.delete_episode_file(project,e)
  db.delete(e)
 db.commit()
 remaining=db.scalars(select(Episode).where(Episode.project_id==pid).order_by(Episode.number,Episode.id)).all()
 renumbered_count=0
 for i,e in enumerate(remaining,start=1):
  if e.number!=i:
   # episode_file_path names files by number ("0004_<id>.md"), so a plain
   # write after renumbering would leave the old-numbered file orphaned —
   # capture that path before mutating e.number, then remove it once the
   # new one has been written under the new number.
   old_path=file_sync.episode_file_path(project,e)
   e.number=i
   db.flush()
   try:
    old_path.unlink(missing_ok=True)
   except OSError:
    logger.exception('Failed to remove stale episode file for episode %s',e.id)
   file_sync.write_episode_file(project,e)
   renumbered_count+=1
 db.commit()
 for e in remaining:db.refresh(e)
 return EpisodeBulkDeleteResult(deleted_count=deleted_count,renumbered_count=renumbered_count,episodes=remaining)
@app.get('/api/v1/episodes/{eid}/revisions',response_model=list[EpisodeRevisionListOut])
def episode_revisions(eid:int,db:Session=Depends(get_db)):
 crud_get_or_404(db,Episode,eid,'Episode')
 return list(db.scalars(select(EpisodeRevision).where(EpisodeRevision.episode_id==eid).order_by(EpisodeRevision.id.desc())).all())
@app.get('/api/v1/episodes/{eid}/revisions/{rid}',response_model=EpisodeRevisionOut)
def episode_revision_get(eid:int,rid:int,db:Session=Depends(get_db)):
 r=db.get(EpisodeRevision,rid)
 if not r or r.episode_id!=eid:raise HTTPException(404,'Revision not found')
 return r
@app.post('/api/v1/episodes/{eid}/revisions/{rid}/restore',response_model=EpisodeOut)
def episode_revision_restore(eid:int,rid:int,db:Session=Depends(get_db)):
 e=crud_get_or_404(db,Episode,eid,'Episode')
 r=db.get(EpisodeRevision,rid)
 if not r or r.episode_id!=eid:raise HTTPException(404,'Revision not found')
 snapshot_revision(db,e)
 e.title=r.title;e.summary=r.summary;e.content=r.content
 db.commit();db.refresh(e)
 file_sync.write_episode_file(e.project,e)
 return e
@app.get('/api/v1/projects/{pid}/characters',response_model=list[CharacterOut])
def chars(pid:int,limit:int=200,offset:int=0,db:Session=Depends(get_db)):return crud_list(db,Character,pid,limit,offset)
@app.post('/api/v1/projects/{pid}/characters',response_model=CharacterOut)
def char_add(pid:int,x:CharacterCreate,db:Session=Depends(get_db)):o=Character(project_id=pid,**x.model_dump());db.add(o);db.commit();db.refresh(o);return o
@app.put('/api/v1/characters/{cid}',response_model=CharacterOut)
def char_put(cid:int,x:CharacterUpdate,db:Session=Depends(get_db)):return crud_update(db,Character,cid,x,'Character')
@app.delete('/api/v1/characters/{cid}',status_code=204)
def char_delete(cid:int,db:Session=Depends(get_db)):crud_delete(db,Character,cid,'Character')
@app.get('/api/v1/projects/{pid}/world',response_model=list[WorldOut])
def worlds(pid:int,limit:int=200,offset:int=0,db:Session=Depends(get_db)):return crud_list(db,WorldEntity,pid,limit,offset)
@app.post('/api/v1/projects/{pid}/world',response_model=WorldOut)
def world_add(pid:int,x:WorldCreate,db:Session=Depends(get_db)):o=WorldEntity(project_id=pid,**x.model_dump());db.add(o);db.commit();db.refresh(o);return o
@app.put('/api/v1/world/{wid}',response_model=WorldOut)
def world_put(wid:int,x:WorldUpdate,db:Session=Depends(get_db)):return crud_update(db,WorldEntity,wid,x,'World entity')
@app.delete('/api/v1/world/{wid}',status_code=204)
def world_delete(wid:int,db:Session=Depends(get_db)):crud_delete(db,WorldEntity,wid,'World entity')
@app.get('/api/v1/projects/{pid}/plots',response_model=list[PlotOut])
def plots(pid:int,limit:int=200,offset:int=0,db:Session=Depends(get_db)):return crud_list(db,Plot,pid,limit,offset)
@app.post('/api/v1/projects/{pid}/plots',response_model=PlotOut)
def plot_add(pid:int,x:PlotCreate,db:Session=Depends(get_db)):o=Plot(project_id=pid,**x.model_dump());db.add(o);db.commit();db.refresh(o);return o
@app.put('/api/v1/plots/{pid}',response_model=PlotOut)
def plot_put(pid:int,x:PlotUpdate,db:Session=Depends(get_db)):return crud_update(db,Plot,pid,x,'Plot')
@app.delete('/api/v1/plots/{pid}',status_code=204)
def plot_delete(pid:int,db:Session=Depends(get_db)):crud_delete(db,Plot,pid,'Plot')
@app.get('/api/v1/projects/{pid}/foreshadowings',response_model=list[ForeshadowOut])
def fs(pid:int,limit:int=200,offset:int=0,db:Session=Depends(get_db)):return crud_list(db,Foreshadowing,pid,limit,offset)
@app.post('/api/v1/projects/{pid}/foreshadowings',response_model=ForeshadowOut)
def fs_add(pid:int,x:ForeshadowCreate,db:Session=Depends(get_db)):o=Foreshadowing(project_id=pid,**x.model_dump());db.add(o);db.commit();db.refresh(o);return o
@app.put('/api/v1/foreshadowings/{fid}',response_model=ForeshadowOut)
def fs_put(fid:int,x:ForeshadowUpdate,db:Session=Depends(get_db)):return crud_update(db,Foreshadowing,fid,x,'Foreshadowing')
@app.delete('/api/v1/foreshadowings/{fid}',status_code=204)
def fs_delete(fid:int,db:Session=Depends(get_db)):crud_delete(db,Foreshadowing,fid,'Foreshadowing')
@app.get('/api/v1/projects/{pid}/character-relations',response_model=list[CharacterRelationOut])
def char_relations(pid:int,db:Session=Depends(get_db)):return crud_list(db,CharacterRelation,pid)
@app.post('/api/v1/projects/{pid}/character-relations',response_model=CharacterRelationOut)
def char_relation_add(pid:int,x:CharacterRelationCreate,db:Session=Depends(get_db)):o=CharacterRelation(project_id=pid,**x.model_dump());db.add(o);db.commit();db.refresh(o);return o
@app.delete('/api/v1/character-relations/{rid}',status_code=204)
def char_relation_delete(rid:int,db:Session=Depends(get_db)):crud_delete(db,CharacterRelation,rid,'Character relation')
@app.get('/api/v1/projects/{pid}/world-relations',response_model=list[WorldRelationOut])
def world_relations(pid:int,db:Session=Depends(get_db)):return crud_list(db,WorldRelation,pid)
@app.post('/api/v1/projects/{pid}/world-relations',response_model=WorldRelationOut)
def world_relation_add(pid:int,x:WorldRelationCreate,db:Session=Depends(get_db)):o=WorldRelation(project_id=pid,**x.model_dump());db.add(o);db.commit();db.refresh(o);return o
@app.delete('/api/v1/world-relations/{rid}',status_code=204)
def world_relation_delete(rid:int,db:Session=Depends(get_db)):crud_delete(db,WorldRelation,rid,'World relation')
@app.post('/api/v1/rag/index')
async def rag_index(x:RagIndex,db:Session=Depends(get_db)):
 es=db.scalars(select(Episode).where(Episode.project_id==x.project_id)).all(); cs=[c for e in es for c in chunks(e)]
 try:
  return {'indexed':await index(cs)}
 except Exception as ex:
  logger.exception('RAG index rebuild failed for project %s',x.project_id)
  raise HTTPException(503,f'RAG index rebuild failed: {ex}') from ex
@app.post('/api/v1/rag/search')
async def rag_search(x:RagSearch,db:Session=Depends(get_db)):
 llm_set_project(x.project_id)
 try:
  return {'source':'qdrant','results':await search(x.project_id,x.query,x.limit)}
 except Exception:
  logger.exception('Qdrant search failed for project %s; falling back to PostgreSQL ILIKE search',x.project_id)
  rows=db.scalars(select(Episode).where(Episode.project_id==x.project_id,Episode.content.ilike('%'+x.query+'%')).limit(x.limit)).all()
  return {'source':'postgresql','results':[{'episode_id':e.id,'title':e.title,'text':e.content} for e in rows]}
@app.post('/api/v1/rag/search-all')
async def rag_search_all(x:RagSearchAll,db:Session=Depends(get_db)):
 try:
  return {'source':'qdrant','results':await search_all_projects(x.query,x.limit)}
 except Exception:
  logger.exception('Cross-project Qdrant search failed; falling back to PostgreSQL ILIKE search')
  rows=db.scalars(select(Episode).where(Episode.content.ilike('%'+x.query+'%')).limit(x.limit)).all()
  projects={p.id:p.name for p in db.scalars(select(Project)).all()}
  return {'source':'postgresql','results':[{'episode_id':e.id,'project_id':e.project_id,'project_name':projects.get(e.project_id,''),'title':e.title,'text':e.content} for e in rows]}
@app.post('/api/v1/ai/generate')
async def ai(x:AIGenerate,db:Session=Depends(get_db)):
 llm_set_project(x.project_id)
 e=db.get(Episode,x.episode_id) if x.episode_id else None;c=await build(db,x.project_id,e,x.rag_limit)
 ctx_summary={'characters':len(c['characters']),'world':len(c['world']),'plots':len(c['plots']),'foreshadowings':len(c['foreshadowings']),'rag':len(c['rag'])}
 if x.mode=='autowrite':
  if not e:raise HTTPException(400,'episode_id is required for autowrite mode')
  all_eps=list(db.scalars(select(Episode).where(Episode.project_id==x.project_id).order_by(Episode.number)).all())
  prev_eps=[ep for ep in all_eps if ep.number<e.number][-3:]
  next_eps=[ep for ep in all_eps if ep.number>e.number][:3]
  def _ep_ctx(ep):return{'number':ep.number,'title':ep.title,'summary':ep.summary,'content':ep.content[:800]}
  neighbors={'prev':[_ep_ctx(ep) for ep in prev_eps],'next':[_ep_ctx(ep) for ep in next_eps]}
  instr=x.instruction or '作品設定を守り、前後の話と整合性のとれた本文を執筆してください。'
  prompt=f'あなたは長編小説の編集長AIです。作品の正本設定を最優先してください。\n作業:第{e.number}話の本文を執筆する\n\nContext:\n{json.dumps(c,ensure_ascii=False,indent=2)}\n\n前後エピソード（整合性を守ること）:\n{json.dumps(neighbors,ensure_ascii=False,indent=2)}\n\n指示:{instr}\n\n必ず以下のJSON形式のみで出力してください（前後にテキストを置かないこと）:\n{{"title":"エピソードタイトル","content":"本文（Markdown形式）"}}'
  try:t,m=await generate(prompt)
  except Exception as ex:raise HTTPException(503,f'Ollama error: {ex}')
  import re as _re
  title_val=e.title;content_val=t
  try:
   match=_re.search(r'\{[\s\S]*\}',t)
   if match:
    obj=json.loads(match.group(0))
    title_val=obj.get('title',e.title) or e.title
    content_val=obj.get('content',t) or t
  except Exception:pass
  return {'text':content_val,'title':title_val,'model':m,'context':ctx_summary}
 task={'continue':'本文の続きを書く','summary':'本文を要約する','plot':'次の展開を提案する','proofread':'設定・表現・時系列を校正する'}.get(x.mode,'依頼を実行する')
 prompt=f'''あなたは長編小説の編集長AIです。作品の正本設定を最優先してください。\n作業:{task}\n\nContext:\n{json.dumps(c,ensure_ascii=False,indent=2)}\n\n指示:{x.instruction}\n日本語で出力してください。'''
 try:t,m=await generate(prompt)
 except Exception as ex:raise HTTPException(503,f'Ollama error: {ex}')
 return {'text':t,'model':m,'context':ctx_summary}

@app.get('/api/v1/projects/{pid}/chat',response_model=list[ChatMessageOut])
def chat_history(pid:int,limit:int=200,db:Session=Depends(get_db)):
 return list(db.scalars(select(ChatMessage).where(ChatMessage.project_id==pid).order_by(ChatMessage.id).limit(clamp_limit(limit))).all())

@app.post('/api/v1/projects/{pid}/chat',response_model=list[ChatMessageOut])
async def chat_send(pid:int,x:ChatMessageCreate,db:Session=Depends(get_db)):
 crud_get_or_404(db,Project,pid,'Project')
 user_msg=ChatMessage(project_id=pid,role='user',content=x.content);db.add(user_msg);db.commit();db.refresh(user_msg)
 c=await build(db,pid,None,8)
 prompt=f'''あなたは長編小説のAIチャットアシスタントです。作品の正本設定を最優先してください。\n\nContext:\n{json.dumps(c,ensure_ascii=False,indent=2)}\n\n質問:{x.content}\n日本語で出力してください。'''
 try:
  t,_=await generate(prompt)
 except Exception as ex:
  t=f'エラーが発生しました。AIサービスの状態を確認してください。（{ex}）'
 assistant_msg=ChatMessage(project_id=pid,role='assistant',content=t);db.add(assistant_msg);db.commit();db.refresh(assistant_msg)
 return [user_msg,assistant_msg]

@app.delete('/api/v1/projects/{pid}/chat',status_code=204)
def chat_clear(pid:int,db:Session=Depends(get_db)):
 for m in db.scalars(select(ChatMessage).where(ChatMessage.project_id==pid)).all():db.delete(m)
 db.commit()


@app.get('/api/v1/projects/{pid}/characters/{cid}/states',response_model=list[CharacterStateOut])
def character_states(pid:int,cid:int,db:Session=Depends(get_db)):
    return list(db.scalars(select(CharacterState).where(CharacterState.project_id==pid,CharacterState.character_id==cid).order_by(CharacterState.episode_number.desc())).all())

@app.get('/api/v1/projects/{pid}/continuity/issues',response_model=list[ContinuityIssueOut])
def continuity_issues(pid:int,db:Session=Depends(get_db)):
    return list(db.scalars(select(ContinuityIssue).where(ContinuityIssue.project_id==pid).order_by(ContinuityIssue.id.desc()).limit(100)).all())

@app.post('/api/v1/continuity/check')
async def continuity_check(x:ContinuityCheck,db:Session=Depends(get_db)):
    llm_set_project(x.project_id)
    try:
        issues=await check_continuity(db,x.project_id,x.episode_id)
        return {'count':len(issues),'issues':[ContinuityIssueOut.model_validate(i).model_dump() for i in issues]}
    except Exception as ex: raise HTTPException(503,str(ex))

@app.post('/api/v1/projects/{pid}/reflect-to-novel')
async def reflect_to_novel(pid:int,x:ReflectEntitiesRequest,db:Session=Depends(get_db)):
    if not db.get(Project,pid): raise HTTPException(404,'Project not found')
    llm_set_project(pid)
    char_updates=0
    if x.kind in ('characters','all'):
        recent=db.scalars(select(Episode).where(Episode.project_id==pid).order_by(Episode.number.desc()).limit(3)).all()
        for ep in recent:
            if ep.content.strip():
                try:
                    states=await update_character_states(db,pid,ep)
                    char_updates+=len(states)
                except Exception:
                    logger.exception('Character-state update failed during reflect for episode %s',ep.id)
    try:
        issues=await check_continuity(db,pid)
    except Exception as ex: raise HTTPException(503,str(ex))
    return {'character_updates':char_updates,'issue_count':len(issues),'issues':[ContinuityIssueOut.model_validate(i).model_dump() for i in issues]}

@app.post('/api/v1/episodes/{eid}/character-states')
async def character_state_update(eid:int,db:Session=Depends(get_db)):
    e=db.get(Episode,eid)
    if not e: raise HTTPException(404,'Episode not found')
    try:
        states=await update_character_states(db,e.project_id,e)
        return {'count':len(states),'states':[CharacterStateOut.model_validate(x).model_dump() for x in states]}
    except Exception as ex: raise HTTPException(503,str(ex))

@app.get('/api/v1/projects/{pid}/graphs/characters', response_model=GraphOut)
def character_graph(pid:int,db:Session=Depends(get_db)):
    chars=list(db.scalars(select(Character).where(Character.project_id==pid).order_by(Character.id)).all())
    nodes=[GraphNode(id=c.id,label=c.name,node_type='character',meta={'role':c.role,'status':c.status}) for c in chars]
    edges=[]
    rels=list(db.scalars(select(CharacterRelation).where(CharacterRelation.project_id==pid)).all())
    for r in rels: edges.append(GraphEdge(source=r.from_character_id,target=r.to_character_id,label=r.relation_type,weight=r.strength,meta={'description':r.description}))
    # Fallback/augmentation: co-occurrence in episode text creates weak semantic links.
    eps=list(db.scalars(select(Episode).where(Episode.project_id==pid)).all())
    for i,a in enumerate(chars):
        for b in chars[i+1:]:
            count=sum(1 for e in eps if a.name in (e.content or '') and b.name in (e.content or ''))
            if count and not any((x.source==a.id and x.target==b.id) or (x.source==b.id and x.target==a.id) for x in edges):
                edges.append(GraphEdge(source=a.id,target=b.id,label='共演',weight=min(count,5),meta={'episodes':count}))
    return GraphOut(nodes=nodes,edges=edges)

@app.get('/api/v1/projects/{pid}/graphs/world', response_model=GraphOut)
def world_graph(pid:int,db:Session=Depends(get_db)):
    worlds=list(db.scalars(select(WorldEntity).where(WorldEntity.project_id==pid).order_by(WorldEntity.id)).all())
    nodes=[GraphNode(id=w.id,label=w.name,node_type='world',meta={'type':w.entity_type,'location':w.location,'era':w.era}) for w in worlds]
    edges=[]
    rels=list(db.scalars(select(WorldRelation).where(WorldRelation.project_id==pid)).all())
    for r in rels: edges.append(GraphEdge(source=r.from_world_id,target=r.to_world_id,label=r.relation_type,weight=r.strength,meta={'description':r.description}))
    eps=list(db.scalars(select(Episode).where(Episode.project_id==pid)).all())
    for i,a in enumerate(worlds):
        for b in worlds[i+1:]:
            count=sum(1 for e in eps if a.name in (e.content or '') and b.name in (e.content or ''))
            if count and not any((x.source==a.id and x.target==b.id) or (x.source==b.id and x.target==a.id) for x in edges):
                edges.append(GraphEdge(source=a.id,target=b.id,label='共起',weight=min(count,5),meta={'episodes':count}))
    return GraphOut(nodes=nodes,edges=edges)

@app.get('/api/v1/projects/{pid}/graphs/timeline', response_model=GraphOut)
def timeline_graph(pid:int,db:Session=Depends(get_db)):
    eps=list(db.scalars(select(Episode).where(Episode.project_id==pid).order_by(Episode.number)).all())
    events=list(db.scalars(select(TimelineEvent).where(TimelineEvent.project_id==pid).order_by(TimelineEvent.episode_number,TimelineEvent.id)).all())
    nodes=[]
    for e in eps:
        nodes.append(GraphNode(id=1000000+e.id,label=f'EP.{e.number} {e.title}',node_type='episode',meta={'episode':e.number,'summary':e.summary}))
    for t in events:
        nodes.append(GraphNode(id=2000000+t.id,label=t.title,node_type='event',meta={'episode':t.episode_number,'world_time':t.world_time,'description':t.description}))
    edges=[]
    for a,b in zip(eps,eps[1:]): edges.append(GraphEdge(source=1000000+a.id,target=1000000+b.id,label='次話',weight=1))
    for t in events: edges.append(GraphEdge(source=1000000+next((e.id for e in eps if e.number==t.episode_number),0),target=2000000+t.id,label=t.world_time or '出来事',weight=1))
    return GraphOut(nodes=nodes,edges=edges)


@app.get('/api/v1/projects/{pid}/story-twin', response_model=TwinOut)
def story_twin(pid:int,db:Session=Depends(get_db)):
    p=db.get(Project,pid)
    if not p: raise HTTPException(404,'Project not found')
    # Build the Digital Twin from the authoritative relational model plus derived graph views.
    eps=list(db.scalars(select(Episode).where(Episode.project_id==pid).order_by(Episode.number)).all())
    chars=list(db.scalars(select(Character).where(Character.project_id==pid)).all())
    worlds=list(db.scalars(select(WorldEntity).where(WorldEntity.project_id==pid)).all())
    plots=list(db.scalars(select(Plot).where(Plot.project_id==pid)).all())
    fs=list(db.scalars(select(Foreshadowing).where(Foreshadowing.project_id==pid)).all())
    states=list(db.scalars(select(CharacterState).where(CharacterState.project_id==pid).order_by(CharacterState.episode_number.desc(),CharacterState.id.desc()).limit(50)).all())
    issues=list(db.scalars(select(ContinuityIssue).where(ContinuityIssue.project_id==pid,ContinuityIssue.status=='open')).all())
    cg=character_graph(pid,db); wg=world_graph(pid,db); tg=timeline_graph(pid,db)
    completed=sum(1 for e in eps if (e.content or '').strip())
    open_fs=sum(1 for f in fs if f.status=='open')
    high=sum(1 for i in issues if i.severity=='high')
    # Coverage is a practical quality signal, not an AI confidence score.
    coverage=round((completed/len(eps))*100) if eps else 0
    health_score=max(0,min(100,round(100 - high*15 - max(0,len(issues)-high)*4 + min(20,coverage*0.2))))
    health_label='healthy' if health_score>=85 else ('attention' if health_score>=60 else 'risk')
    recent=[CharacterStateOut.model_validate(x).model_dump() for x in states]
    return TwinOut(
      project={'id':p.id,'name':p.name,'genre':p.genre,'description':p.description},
      metrics={'episodes':len(eps),'characters':len(chars),'world_entities':len(worlds),'plots':len(plots),'foreshadowings':len(fs),'states':len(states),'continuity_open':len(issues),'continuity_high':high,'graph_nodes':len(cg.nodes)+len(wg.nodes)+len(tg.nodes),'graph_edges':len(cg.edges)+len(wg.edges)+len(tg.edges)},
      health={'score':health_score,'label':health_label,'episode_coverage':coverage,'explanation':'作品の構造化データ・状態履歴・未解決矛盾から算出した運用指標です。'},
      characters=cg,world=wg,timeline=tg,recent_states=recent,
      continuity={'open':len(issues),'high':high,'medium':sum(1 for i in issues if i.severity=='medium'),'low':sum(1 for i in issues if i.severity=='low')},
      active_plots=[{'id':x.id,'title':x.title,'status':x.status,'start_episode':x.start_episode,'end_episode':x.end_episode} for x in plots if x.status in ('active','planned')],
      open_foreshadowings=[{'id':x.id,'title':x.title,'setup_episode':x.setup_episode,'payoff_episode':x.payoff_episode,'status':x.status} for x in fs if x.status=='open']
    )

@app.get('/api/v1/projects/{pid}/timeline',response_model=list[TimelineOut])
def timeline(pid:int,limit:int=200,offset:int=0,db:Session=Depends(get_db)): return list(db.scalars(select(TimelineEvent).where(TimelineEvent.project_id==pid).order_by(TimelineEvent.episode_number,TimelineEvent.id).limit(clamp_limit(limit)).offset(max(0,offset))).all())
@app.post('/api/v1/projects/{pid}/timeline',response_model=TimelineOut)
def timeline_add(pid:int,x:TimelineCreate,db:Session=Depends(get_db)):
    o=TimelineEvent(project_id=pid,**x.model_dump());db.add(o);db.commit();db.refresh(o);return o
@app.put('/api/v1/timeline/{tid}',response_model=TimelineOut)
def timeline_put(tid:int,x:TimelineUpdate,db:Session=Depends(get_db)):return crud_update(db,TimelineEvent,tid,x,'Timeline event')
@app.delete('/api/v1/timeline/{tid}',status_code=204)
def timeline_delete(tid:int,db:Session=Depends(get_db)):crud_delete(db,TimelineEvent,tid,'Timeline event')

def _job_progress(job,db):
    """Derive display-friendly progress for an AutoWriteJob.

    Pure of side effects so it's cheap to unit test: takes the job row and a
    db session, and reads (never writes) the hierarchy tables to figure out
    how far the Series/Arc/Mini Arc/Episode planners and the Writer have
    actually gotten.
    """
    total_episodes=max(0,job.end_episode-job.start_episode+1)
    series_planned=bool(db.scalar(select(SeriesPlan.id).where(SeriesPlan.project_id==job.project_id)))
    arcs_planned=len(db.scalars(select(ArcPlan.id).where(ArcPlan.project_id==job.project_id)).all())
    mini_arcs_planned=len(db.scalars(select(MiniArcPlan.id).where(MiniArcPlan.project_id==job.project_id)).all())
    episodes_planned=len(db.scalars(select(EpisodePlan.id).where(EpisodePlan.project_id==job.project_id)).all())
    episodes_written=len(db.scalars(select(Episode.id).where(Episode.project_id==job.project_id,Episode.number>=job.start_episode,Episode.number<=job.end_episode,Episode.content!='')).all())

    msg=job.last_message or ''
    in_progress_completed=min(max(job.current_episode-1,0),total_episodes)
    if job.status=='completed':
        phase='completed'; completed=total_episodes
    elif job.status=='stopped':
        phase='stopped'; completed=in_progress_completed
    elif job.status=='error':
        phase='error'; completed=in_progress_completed
    elif not series_planned or 'Series Planner' in msg:
        phase='series_planner'; completed=0
    elif '階層Planner' in msg:
        phase='arc_planner'; completed=in_progress_completed
    elif 'Controller preflight' in msg:
        phase='controller_preflight'; completed=in_progress_completed
    elif 'Writer (' in msg:
        phase='writer'; completed=in_progress_completed
    elif 'Controller' in msg:
        phase='controller_gate'; completed=in_progress_completed
    else:
        phase='queued'; completed=in_progress_completed

    progress_percent=round(completed/total_episodes*100,1) if total_episodes else 0.0
    progress_percent=max(0.0,min(100.0,progress_percent))
    return {
        'progress_percent':progress_percent,'completed_episodes':completed,'total_episodes':total_episodes,
        'current_phase':phase,'series_planned':series_planned,'arcs_planned':arcs_planned,
        'mini_arcs_planned':mini_arcs_planned,'episodes_planned':episodes_planned,'episodes_written':episodes_written,
    }

def _job_out(job,db):
    return AutoWriteJobOut(**{c.name:getattr(job,c.name) for c in AutoWriteJob.__table__.columns},**_job_progress(job,db))

@app.post('/api/v1/auto-write/start',response_model=AutoWriteJobOut)
async def auto_write_start(x:AutoWriteStart,db:Session=Depends(get_db)):
    p=db.get(Project,x.project_id)
    if not p:raise HTTPException(404,'Project not found')
    job=AutoWriteJob(project_id=x.project_id,start_episode=x.start_episode,end_episode=x.end_episode,current_episode=x.start_episode,status='queued',last_message='キューに追加しました',premise=x.premise,overwrite=x.overwrite)
    if x.writer_model:job.writer_model=x.writer_model
    if x.controller_model:job.controller_model=x.controller_model
    db.add(job);db.commit();db.refresh(job)
    task=asyncio.create_task(run_job(job.id))
    auto_write_running[job.id]=task
    return _job_out(job,db)

@app.post('/api/v1/auto-write/{job_id}/stop',response_model=AutoWriteJobOut)
def auto_write_stop(job_id:int,db:Session=Depends(get_db)):
    job=crud_get_or_404(db,AutoWriteJob,job_id,'Auto-write job')
    if job.status=='running':job.status='stopping';job.last_message='停止要求を受け付けました';db.commit();db.refresh(job)
    return _job_out(job,db)

@app.get('/api/v1/auto-write/{job_id}',response_model=AutoWriteJobOut)
def auto_write_status(job_id:int,db:Session=Depends(get_db)):
    job=crud_get_or_404(db,AutoWriteJob,job_id,'Auto-write job')
    return _job_out(job,db)

@app.get('/api/v1/projects/{pid}/auto-write/jobs',response_model=list[AutoWriteJobOut])
def auto_write_jobs(pid:int,db:Session=Depends(get_db)):
    jobs=db.scalars(select(AutoWriteJob).where(AutoWriteJob.project_id==pid).order_by(AutoWriteJob.id.desc()).limit(20)).all()
    return [_job_out(j,db) for j in jobs]

ACTIVE_JOB_STATUSES=('queued','running','stopping')
@app.get('/api/v1/auto-write/{job_id}/stream')
async def auto_write_stream(job_id:int):
    async def gen():
        while True:
            d=SessionLocal()
            try:
                job=d.get(AutoWriteJob,job_id)
                if not job:
                    yield f'data: {json.dumps({"error":"not_found"})}\n\n'
                    return
                payload=_job_out(job,d).model_dump(mode='json')
                yield f'data: {json.dumps(payload,ensure_ascii=False)}\n\n'
                if job.status not in ACTIVE_JOB_STATUSES:
                    return
            finally:
                d.close()
            await asyncio.sleep(1.5)
    return StreamingResponse(gen(),media_type='text/event-stream',headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no'})
