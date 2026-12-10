from __future__ import annotations
import io, json, os, random, re, secrets, smtplib, tempfile, threading, logging
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Optional
import httpx
from authlib.integrations.starlette_client import OAuth
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from jose import JWTError, jwt
from pydantic import BaseModel, EmailStr, Field
from pwdlib import PasswordHash
from pypdf import PdfReader
from docx import Document
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, JSON, String, Text, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import NullPool

load_dotenv()
ROOT=Path(__file__).resolve().parent.parent
IS_VERCEL=bool(os.getenv('VERCEL'))
UPLOAD_ROOT=Path(os.getenv('UPLOAD_DIR','/tmp/brilliq-uploads' if IS_VERCEL else str(ROOT/'uploads')))
try: UPLOAD_ROOT.mkdir(parents=True,exist_ok=True)
except OSError: logging.exception('Upload directory is not writable')
_raw_db_url=os.getenv('DATABASE_URL','').strip()
if not IS_VERCEL and not _raw_db_url:_raw_db_url=f"sqlite:///{ROOT/'brilliq.db'}"
if _raw_db_url.startswith('postgres://'):_raw_db_url='postgresql+psycopg://'+_raw_db_url[len('postgres://'):]
elif _raw_db_url.startswith('postgresql://'):_raw_db_url='postgresql+psycopg://'+_raw_db_url[len('postgresql://'):]
DB_URL=_raw_db_url
if IS_VERCEL and DB_URL.startswith('sqlite'):DB_URL=''
_engine_options={'connect_args':{'check_same_thread':False},'pool_pre_ping':True} if DB_URL.startswith('sqlite') else {'pool_pre_ping':True,'poolclass':NullPool if IS_VERCEL else None}
_engine_options={k:v for k,v in _engine_options.items() if v is not None}
engine=create_engine(DB_URL,**_engine_options) if DB_URL else None
SessionLocal=sessionmaker(bind=engine,autoflush=False,expire_on_commit=False) if engine else None
JWT_SECRET=os.getenv('JWT_SECRET','dev-only-change-me');JWT_ALG='HS256';JWT_HOURS=int(os.getenv('JWT_HOURS','24'))
MAX_BYTES=int(os.getenv('MAX_UPLOAD_MB','25'))*1024*1024
pwd=PasswordHash.recommended()
class Base(DeclarativeBase):pass
_DB_READY=False
_DB_LOCK=threading.Lock()
def ensure_database():
 global _DB_READY
 if engine is None or SessionLocal is None:raise HTTPException(503,'Production database is not configured. Set DATABASE_URL to a managed PostgreSQL database in Vercel.')
 if not _DB_READY:
  try:
   with _DB_LOCK:
    if not _DB_READY:
     Base.metadata.create_all(engine)
     # Lightweight migration for installations created before class creator tracking.
     from sqlalchemy import inspect
     if 'classes' in inspect(engine).get_table_names() and 'created_by' not in {c['name'] for c in inspect(engine).get_columns('classes')}:
      with engine.begin() as conn:conn.exec_driver_sql('ALTER TABLE classes ADD COLUMN created_by INTEGER')
     _DB_READY=True
  except Exception as exc:
   logging.exception('Brill IQ database initialization failed')
   raise HTTPException(503,'Database unavailable or schema initialization failed. Check the Vercel DATABASE_URL and database access.') from exc
class User(Base):
 __tablename__='users';id:Mapped[int]=mapped_column(primary_key=True);name:Mapped[str]=mapped_column(String(160));email:Mapped[str]=mapped_column(String(320),unique=True,index=True);phone:Mapped[Optional[str]]=mapped_column(String(40),nullable=True);password_hash:Mapped[Optional[str]]=mapped_column(String(255),nullable=True);google_sub:Mapped[Optional[str]]=mapped_column(String(255),unique=True,nullable=True);role:Mapped[str]=mapped_column(String(30),default='instructor');created_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=lambda:datetime.now(timezone.utc))
class Workspace(Base):
 __tablename__='workspaces';id:Mapped[int]=mapped_column(primary_key=True);name:Mapped[str]=mapped_column(String(180));school_name:Mapped[Optional[str]]=mapped_column(String(180),nullable=True);owner_id:Mapped[int]=mapped_column(ForeignKey('users.id'),index=True)
class Membership(Base):
 __tablename__='memberships';id:Mapped[int]=mapped_column(primary_key=True);workspace_id:Mapped[int]=mapped_column(ForeignKey('workspaces.id'),index=True);user_id:Mapped[int]=mapped_column(ForeignKey('users.id'),index=True);role:Mapped[str]=mapped_column(String(30),default='owner')
class ClassRoom(Base):
 __tablename__='classes';id:Mapped[int]=mapped_column(primary_key=True);workspace_id:Mapped[int]=mapped_column(ForeignKey('workspaces.id'),index=True);created_by:Mapped[Optional[int]]=mapped_column(Integer,nullable=True,index=True);title:Mapped[str]=mapped_column(String(180));join_code:Mapped[str]=mapped_column(String(30),unique=True,index=True,default=lambda:secrets.token_urlsafe(8));join_policy:Mapped[str]=mapped_column(String(30),default='approval')
class JoinRequest(Base):
 __tablename__='class_join_requests';id:Mapped[int]=mapped_column(primary_key=True);class_id:Mapped[int]=mapped_column(ForeignKey('classes.id'),index=True);user_id:Mapped[int]=mapped_column(ForeignKey('users.id'),index=True);status:Mapped[str]=mapped_column(String(30),default='pending')
class ClassEnrollment(Base):
 __tablename__='class_enrollments';id:Mapped[int]=mapped_column(primary_key=True);class_id:Mapped[int]=mapped_column(ForeignKey('classes.id'),index=True);user_id:Mapped[int]=mapped_column(ForeignKey('users.id'),index=True);created_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=lambda:datetime.now(timezone.utc))
class Material(Base):
 __tablename__='materials';id:Mapped[int]=mapped_column(primary_key=True);workspace_id:Mapped[int]=mapped_column(ForeignKey('workspaces.id'),index=True);owner_id:Mapped[int]=mapped_column(ForeignKey('users.id'),index=True);filename:Mapped[str]=mapped_column(String(255));mime_type:Mapped[str]=mapped_column(String(120));object_key:Mapped[str]=mapped_column(String(500));extracted_text:Mapped[str]=mapped_column(Text,default='');sections:Mapped[list]=mapped_column(JSON,default=list);warnings:Mapped[list]=mapped_column(JSON,default=list);created_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=lambda:datetime.now(timezone.utc))
class Quiz(Base):
 __tablename__='quizzes';id:Mapped[int]=mapped_column(primary_key=True);workspace_id:Mapped[int]=mapped_column(ForeignKey('workspaces.id'),index=True);class_id:Mapped[Optional[int]]=mapped_column(ForeignKey('classes.id'),nullable=True);owner_id:Mapped[int]=mapped_column(ForeignKey('users.id'),index=True);title:Mapped[str]=mapped_column(String(240));slug:Mapped[str]=mapped_column(String(260),unique=True,index=True);description:Mapped[str]=mapped_column(Text,default='');questions:Mapped[list]=mapped_column(JSON,default=list);source_ids:Mapped[list]=mapped_column(JSON,default=list);settings:Mapped[dict]=mapped_column(JSON,default=dict);allowed_emails:Mapped[list]=mapped_column(JSON,default=list);published:Mapped[bool]=mapped_column(Boolean,default=False);created_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=lambda:datetime.now(timezone.utc));updated_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=lambda:datetime.now(timezone.utc),onupdate=lambda:datetime.now(timezone.utc))
class Attempt(Base):
 __tablename__='attempts';id:Mapped[int]=mapped_column(primary_key=True);quiz_id:Mapped[int]=mapped_column(ForeignKey('quizzes.id'),index=True);participant_user_id:Mapped[Optional[int]]=mapped_column(ForeignKey('users.id'),nullable=True);participant_name:Mapped[str]=mapped_column(String(160));participant_email:Mapped[str]=mapped_column(String(320),index=True);participant_phone:Mapped[Optional[str]]=mapped_column(String(40),nullable=True);question_order:Mapped[list]=mapped_column(JSON,default=list);answers:Mapped[list]=mapped_column(JSON,default=list);score:Mapped[Optional[float]]=mapped_column(Float,nullable=True);elapsed_ms:Mapped[Optional[int]]=mapped_column(Integer,nullable=True);status:Mapped[str]=mapped_column(String(30),default='in_progress');started_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=lambda:datetime.now(timezone.utc));submitted_at:Mapped[Optional[datetime]]=mapped_column(DateTime(timezone=True),nullable=True)
class Dispute(Base):
 __tablename__='disputes';id:Mapped[int]=mapped_column(primary_key=True);attempt_id:Mapped[int]=mapped_column(ForeignKey('attempts.id'),index=True);question_id:Mapped[str]=mapped_column(String(80));reason:Mapped[str]=mapped_column(Text);status:Mapped[str]=mapped_column(String(30),default='open');reviewer_note:Mapped[Optional[str]]=mapped_column(Text,nullable=True)
class Certificate(Base):
 __tablename__='certificates';id:Mapped[int]=mapped_column(primary_key=True);workspace_id:Mapped[int]=mapped_column(ForeignKey('workspaces.id'),index=True);attempt_id:Mapped[Optional[int]]=mapped_column(ForeignKey('attempts.id'),nullable=True);student_name:Mapped[str]=mapped_column(String(160));student_email:Mapped[str]=mapped_column(String(320));school_name:Mapped[str]=mapped_column(String(180));course_name:Mapped[str]=mapped_column(String(180));completion_date:Mapped[str]=mapped_column(String(20));token:Mapped[str]=mapped_column(String(64),unique=True,default=lambda:secrets.token_urlsafe(24))
class EmailJob(Base):
 __tablename__='email_jobs';id:Mapped[int]=mapped_column(primary_key=True);attempt_id:Mapped[int]=mapped_column(ForeignKey('attempts.id'),index=True);scheduled_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),index=True);status:Mapped[str]=mapped_column(String(20),default='pending');last_error:Mapped[Optional[str]]=mapped_column(Text,nullable=True)
class ArchivedItem(Base):
 __tablename__='archived_items';id:Mapped[int]=mapped_column(primary_key=True);workspace_id:Mapped[int]=mapped_column(ForeignKey('workspaces.id'),index=True);entity_type:Mapped[str]=mapped_column(String(30),index=True);entity_id:Mapped[int]=mapped_column(Integer,index=True);archived_by:Mapped[int]=mapped_column(ForeignKey('users.id'),index=True);archived_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=lambda:datetime.now(timezone.utc))
app=FastAPI(title='Brill IQ API',version='0.1.0')
app.add_middleware(CORSMiddleware,allow_origins=[x.strip() for x in os.getenv('CORS_ORIGINS','*').split(',')],allow_credentials=True,allow_methods=['*'],allow_headers=['*'])
def get_db():
 ensure_database()
 db=SessionLocal()
 try:yield db
 finally:db.close()
def utcnow():return datetime.now(timezone.utc)
def token_for(user):return jwt.encode({'sub':str(user.id),'email':user.email,'role':user.role,'exp':utcnow()+timedelta(hours=JWT_HOURS)},JWT_SECRET,algorithm=JWT_ALG)
def get_user(request:Request,db:Session=Depends(get_db)):
 h=request.headers.get('Authorization','');t=h[7:] if h.lower().startswith('bearer ') else request.cookies.get('brilliq_access')
 if not t:raise HTTPException(401,'Sign in to continue')
 try:u_id=int(jwt.decode(t,JWT_SECRET,algorithms=[JWT_ALG])['sub'])
 except Exception:raise HTTPException(401,'Session expired')
 u=db.get(User,u_id)
 if not u or u.role=='closed':raise HTTPException(401,'Account not found or closed')
 return u
def workspace_for(db,user,workspace_id=None):
 if workspace_id:
  m=db.scalar(select(Membership).where(Membership.workspace_id==workspace_id,Membership.user_id==user.id))
  if not m:raise HTTPException(403,'No access to this workspace')
  return db.get(Workspace,workspace_id)
 ws=db.scalar(select(Workspace).join(Membership).where(Membership.user_id==user.id).order_by(Workspace.id))
 if not ws:
  ws=Workspace(name='My school',school_name='My school',owner_id=user.id);db.add(ws);db.flush();db.add(Membership(workspace_id=ws.id,user_id=user.id,role='owner'));db.commit();db.refresh(ws)
 return ws
def can_edit(db,quiz,user):
 m=db.scalar(select(Membership).where(Membership.workspace_id==quiz.workspace_id,Membership.user_id==user.id))
 return bool(m and m.role in {'owner','editor','instructor'})
def is_archived(db,entity_type,entity_id):
 return db.scalar(select(ArchivedItem.id).where(ArchivedItem.entity_type==entity_type,ArchivedItem.entity_id==entity_id)) is not None
def membership_role(db,workspace_id,user_id):
 m=db.scalar(select(Membership).where(Membership.workspace_id==workspace_id,Membership.user_id==user_id))
 return m.role if m else None
def archive_title(db,entry):
 model={'quiz':Quiz,'material':Material,'class':ClassRoom}.get(entry.entity_type)
 item=db.get(model,entry.entity_id) if model else None
 if not item:return '(item no longer available)'
 return item.title if entry.entity_type in {'quiz','class'} else item.filename
def user_payload(u):return {'id':u.id,'name':u.name,'email':u.email,'phone':u.phone,'role':u.role}

class RegisterIn(BaseModel):name:str=Field(min_length=1,max_length=160);email:EmailStr;password:str=Field(min_length=8,max_length=120);phone:Optional[str]=None;workspace_name:str='My school'
class LoginIn(BaseModel):email:EmailStr;password:str
class ConfirmCloseIn(BaseModel):confirm_email:EmailStr;password:Optional[str]=None
class ProfileUpdateIn(BaseModel):name:str=Field(min_length=1,max_length=160);email:EmailStr;phone:Optional[str]=None
class WorkspaceIn(BaseModel):name:str=Field(min_length=2,max_length=180);school_name:Optional[str]=None
class ClassIn(BaseModel):title:str=Field(min_length=2,max_length=180);join_policy:str='approval'
class QuestionIn(BaseModel):id:Optional[str]=None;prompt:str=Field(min_length=3,max_length=2000);type:str='multiple_choice';options:list[str]=Field(default_factory=list);correct:list[int]=Field(default_factory=list);explanation:str='';source_ref:Optional[str]=None;multi_select:bool=False
class QuizIn(BaseModel):title:str=Field(min_length=2,max_length=240);description:str='';class_id:Optional[int]=None;questions:list[QuestionIn]=Field(min_length=1);settings:dict[str,Any]=Field(default_factory=dict);allowed_emails:list[EmailStr]=Field(default_factory=list);source_material_ids:list[int]=Field(default_factory=list);published:bool=False
class AttemptStart(BaseModel):name:str=Field(min_length=1,max_length=160);email:EmailStr;phone:Optional[str]=None
class AttemptSubmit(BaseModel):answers:list[Any];elapsed_ms:int=Field(ge=0,le=86400000)
class DisputeIn(BaseModel):question_id:str;reason:str=Field(min_length=4,max_length=2000)
class ReviewIn(BaseModel):status:str='reviewed';reviewer_note:str='';award_credit:bool=False
class CertificateIn(BaseModel):attempt_id:Optional[int]=None;student_name:str;student_email:EmailStr;school_name:str;course_name:str;completion_date:str

def extract_docx(data):
 with tempfile.NamedTemporaryFile(suffix='.docx') as f:
  f.write(data);f.flush();doc=Document(f.name)
 sections=[];heading='Document'
 for p in doc.paragraphs:
  text=p.text.strip()
  if not text:continue
  style=(p.style.name or '').lower() if p.style else ''
  if 'heading' in style or style in {'title','subtitle'}:heading=text
  colored=[]
  for run in p.runs:
   try:
    color=str(run.font.color.rgb).upper() if run.font.color and run.font.color.rgb else None
    if color and color not in {'000000','FFFFFF','AUTO'}:colored.append(run.text)
   except Exception:pass
  sections.append({'heading':heading,'text':text,'reference':f'{heading} · paragraph {len(sections)+1}','color_marked':bool(colored),'color_marked_text':colored})
 for ti,table in enumerate(doc.tables,1):
  for ri,row in enumerate(table.rows,1):
   text=' | '.join(c.text.strip() for c in row.cells if c.text.strip())
   if text:sections.append({'heading':heading,'text':text,'reference':f'{heading} · table {ti}, row {ri}','color_marked':False})
 return '\n'.join(('[COLORED_ANSWER] ' if s['color_marked'] else '')+s['text'] for s in sections),sections,[]
def extract_pdf(data):
 reader=PdfReader(io.BytesIO(data))
 if reader.is_encrypted:
  try:reader.decrypt('')
  except Exception:raise HTTPException(422,'Password-protected PDF cannot be read')
 sections=[];warnings=[];texts=[]
 for i,p in enumerate(reader.pages,1):
  text=(p.extract_text() or '').strip()
  if not text:warnings.append(f'Page {i} has no selectable text; OCR is not enabled.');continue
  heading=next((x.strip() for x in text.splitlines() if x.strip()),f'Page {i}')[:180]
  texts.append(text);sections.append({'heading':heading,'text':text,'reference':f'Page {i}','page':i,'color_marked':False})
 return '\n\n'.join(texts),sections,warnings
def extract_file(filename,data):
 ext=Path(filename).suffix.lower()
 if ext=='.docx':return extract_docx(data)
 if ext=='.pdf':return extract_pdf(data)
 if ext in {'.txt','.md','.csv'}:
  text=data.decode('utf-8',errors='replace');sections=[];head='Document'
  for block in re.split(r'\n\s*\n',text):
   block=block.strip()
   if not block:continue
   first=block.splitlines()[0]
   if len(first)<100 and (first.isupper() or first.startswith('#')):head=first.lstrip('# ')
   sections.append({'heading':head,'text':block,'reference':f'{head} · section {len(sections)+1}','color_marked':False})
  return text,sections,[]
 if ext=='.doc':raise HTTPException(415,'Legacy .doc is unsupported; save as .docx')
 raise HTTPException(415,'Supported files: DOCX, PDF, TXT, Markdown and CSV')
def classify_answer(prompt,correct=None):
 s=prompt.lower();score=-.8;evidence=[]
 for pattern in [r'select\s+all',r'choose\s+all',r'all\s+that\s+apply',r'more\s+than\s+one',r'multiple\s+(?:answers|responses)',r'which\s+(?:of\s+the\s+following\s+)?(?:statements|options|items)\s+(?:are|apply|correct|true)']:
  if re.search(pattern,s):score+=2.4;evidence.append(pattern.replace(r'\s+',' '))
 for pattern in [r'which\s+one',r'choose\s+the\s+best',r'best\s+answer',r'what\s+is',r'who\s+is',r'when\s+did']:
  if re.search(pattern,s):score-=1.5;evidence.append(pattern.replace(r'\s+',' '))
 if correct and len(correct)>1:score+=3;evidence.append('multiple marked correct options')
 import math
 prob=1/(1+math.exp(-score));mode='multiple' if prob>=.58 else 'single'
 return {'mode':mode,'confidence':round((prob if mode=='multiple' else 1-prob)*100),'evidence':evidence,'algorithm':'local-weighted-v1'}
def generate_questions(text,sections,limit=12):
 chunks=[]
 for sec in sections:
  for sentence in re.split(r'(?<=[.!?])\s+',sec.get('text','')):
   sentence=sentence.strip()
   if 35<=len(sentence)<=500 and len(re.findall(r'\b\w+\b',sentence))>=6:chunks.append((sentence,sec.get('reference',sec.get('heading','Source section'))))
 seen=set();chunks=[x for x in chunks if not (x[0].lower() in seen or seen.add(x[0].lower()))]
 if len(chunks)<2:raise HTTPException(422,'Not enough readable prose for quiz generation; add at least two useful sentences.')
 stop={'because','throughout','between','therefore','important','different','another','several','however','following','example','students','process'};out=[]
 for i,(sentence,ref) in enumerate(chunks[:limit]):
  m=re.match(r'^([A-Z][\w -]{2,55})\s+(?:is|are|refers to|means|describes)\s+(.+)$',sentence)
  if m:answer=m.group(1).strip();prompt=f'Which term is described here: {m.group(2).strip()}?'
  else:
   words=[w for w in re.findall(r'\b[A-Z][a-zA-Z-]{3,}\b|\b[a-zA-Z-]{7,}\b',sentence) if w.lower() not in stop]
   answer=max(words,key=len) if words else sentence.split()[0].strip('.,;:')
   prompt=sentence.replace(answer,'________',1)
  distract=[]
  for other,_ in chunks:
   for word in re.findall(r'\b[A-Z][a-zA-Z-]{3,}\b|\b[a-zA-Z-]{7,}\b',other):
    if word.lower()!=answer.lower() and word.lower() not in stop and word not in distract:distract.append(word)
   if len(distract)>=3:break
  fallback=['membrane','energy transfer','cell division','adaptation','equilibrium']
  while len(distract)<3:distract.append(fallback[len(distract)])
  out.append({'id':f'q-{i+1}','prompt':prompt,'type':'multiple_choice','options':[answer,*distract[:3]],'correct':[0],'multi_select':False,'explanation':'Source statement: '+sentence,'source_ref':ref,'suggested_format':{'mode':'single','confidence':72,'evidence':['extractive cloze']}})
 return out
def normalize_question(q):
 opts=[str(x).strip() for x in q.get('options',[]) if str(x).strip()];correct=[int(x) for x in q.get('correct',[]) if isinstance(x,int) and 0<=x<len(opts)]
 if len(opts)<2 or not correct:raise HTTPException(422,'Each multiple-choice item needs 2+ options and at least one correct option')
 prompt=str(q.get('prompt','')).strip()
 if not prompt:raise HTTPException(422,'Question prompt is required')
 return {'id':q.get('id') or secrets.token_urlsafe(7),'prompt':prompt,'type':q.get('type','multiple_choice'),'options':opts,'correct':correct,'multi_select':bool(q.get('multi_select',len(correct)>1)),'explanation':str(q.get('explanation','')),'source_ref':q.get('source_ref'),'suggested_format':classify_answer(prompt,correct)}
def public_quiz(q):
 s=q.settings or {}
 return {'id':q.id,'title':q.title,'description':q.description,'questions':[{'id':x['id'],'prompt':x['prompt'],'type':x.get('type'),'options':x.get('options',[]),'multi_select':x.get('multi_select',False)} for x in q.questions],'settings':{'duration_seconds':s.get('duration_seconds'),'per_question_seconds':s.get('per_question_seconds'),'closes_at':s.get('closes_at'),'pass_mark':s.get('pass_mark',0),'show_score':s.get('show_score',True),'show_leaderboard':s.get('show_leaderboard',True),'custom_message':s.get('custom_message',''),'delay_hours':s.get('delay_hours',24),'show_detailed_report':s.get('show_detailed_report',True)}}
def find_quiz(db,slug):
 q=db.scalar(select(Quiz).where(Quiz.slug==slug))
 if not q or not q.published or is_archived(db,'quiz',q.id):raise HTTPException(404,'Published quiz not found')
 return q
def check_window(q):
 s=q.settings or {};n=utcnow()
 for key,code in [('opens_at',403),('closes_at',410)]:
  if s.get(key):
   dt=datetime.fromisoformat(s[key].replace('Z','+00:00'))
   if dt.tzinfo is None:dt=dt.replace(tzinfo=timezone.utc)
   if key=='opens_at' and n<dt:raise HTTPException(code,{'message':'Quiz not open yet','opens_at':s[key]})
   if key=='closes_at' and n>=dt:raise HTTPException(code,'Quiz has closed')
def send_email(to,subject,body):
 host=os.getenv('SMTP_HOST');sender=os.getenv('SMTP_FROM');user=os.getenv('SMTP_USER');password=os.getenv('SMTP_PASSWORD')
 if not host or not sender:raise HTTPException(503,'Email is not configured; set SMTP_HOST and SMTP_FROM')
 msg=EmailMessage();msg['Subject']=subject;msg['From']=sender;msg['To']=to;msg.set_content(body)
 with smtplib.SMTP(host,int(os.getenv('SMTP_PORT','587')),timeout=20) as smtp:
  if os.getenv('SMTP_STARTTLS','true').lower()=='true':smtp.starttls()
  if user:smtp.login(user,password or '')
  smtp.send_message(msg)
async def whatsapp_send(phone,params):
 token=os.getenv('WHATSAPP_ACCESS_TOKEN');pid=os.getenv('WHATSAPP_PHONE_NUMBER_ID');template=os.getenv('WHATSAPP_TEMPLATE_NAME')
 if not all([token,pid,template]):raise HTTPException(503,'Configure WhatsApp Cloud API credentials and an approved template')
 body={'messaging_product':'whatsapp','to':phone,'type':'template','template':{'name':template,'language':{'code':os.getenv('WHATSAPP_TEMPLATE_LANG','en')},'components':[{'type':'body','parameters':[{'type':'text','text':v} for v in params]}]}}
 async with httpx.AsyncClient(timeout=30) as c:r=await c.post(f'https://graph.facebook.com/v21.0/{pid}/messages',headers={'Authorization':f'Bearer {token}'},json=body)
 if r.status_code>=400:raise HTTPException(502,'WhatsApp API: '+r.text[:500])
 return r.json()
def put_storage(filename,data):
 url=os.getenv('SUPABASE_URL');key=os.getenv('SUPABASE_SERVICE_ROLE_KEY');bucket=os.getenv('SUPABASE_STORAGE_BUCKET','brilliq-materials');obj=f"{secrets.token_hex(12)}/{Path(filename).name}"
 if IS_VERCEL and not (url and key):raise HTTPException(503,'Persistent uploads are not configured. Set Supabase Storage credentials before uploading on Vercel.')
 if url and key:
  import httpx as sync_httpx
  r=sync_httpx.put(f'{url.rstrip("/")}/storage/v1/object/{bucket}/{obj}',content=data,headers={'Authorization':f'Bearer {key}','Content-Type':'application/octet-stream','x-upsert':'false'},timeout=60)
  if r.status_code>=400:raise HTTPException(502,'Supabase Storage upload failed: '+r.text[:400])
  return 'supabase:'+obj
 path=UPLOAD_ROOT/obj;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data);return 'local:'+obj

@app.get('/api/health')
def health():
 try:
  ensure_database()
  return {'ok':True,'ready':True,'service':'Brill IQ API','version':app.version,'database':'postgres' if DB_URL.startswith('postgres') else 'sqlite-dev'}
 except HTTPException as exc:
  return {'ok':True,'ready':False,'service':'Brill IQ API','version':app.version,'database':'unconfigured' if not DB_URL else 'unavailable','setup_required':exc.detail}
def create_account(data,role,db):
 email=str(data.email).lower()
 if db.scalar(select(User).where(User.email==email)):raise HTTPException(409,'Email already registered')
 u=User(name=data.name.strip(),email=email,phone=data.phone,password_hash=pwd.hash(data.password),role=role);db.add(u);db.flush()
 ws=Workspace(name=data.workspace_name.strip() or 'My school',school_name=data.workspace_name.strip() or 'My school',owner_id=u.id);db.add(ws);db.flush();db.add(Membership(workspace_id=ws.id,user_id=u.id,role='owner'));db.commit();db.refresh(u);db.refresh(ws)
 return {'access_token':token_for(u),'token_type':'bearer','user':user_payload(u),'workspace':{'id':ws.id,'name':ws.name}}
@app.post('/api/auth/register')
def register(data:RegisterIn,db:Session=Depends(get_db)):return create_account(data,'instructor',db)
@app.post('/api/auth/register-student')
def register_student(data:RegisterIn,db:Session=Depends(get_db)):return create_account(data,'student',db)
@app.post('/api/auth/login')
def login(data:LoginIn,db:Session=Depends(get_db)):
 u=db.scalar(select(User).where(User.email==str(data.email).lower()))
 if not u or not u.password_hash or not pwd.verify(data.password,u.password_hash):raise HTTPException(401,'Email or password incorrect')
 return {'access_token':token_for(u),'token_type':'bearer','user':user_payload(u)}
@app.get('/api/auth/me')
def me(user:User=Depends(get_user)):return {'user':user_payload(user)}
@app.patch('/api/auth/me')
def update_profile(data:ProfileUpdateIn,user:User=Depends(get_user),db:Session=Depends(get_db)):
 email=str(data.email).lower()
 duplicate=db.scalar(select(User).where(User.email==email,User.id!=user.id))
 if duplicate:raise HTTPException(409,'That email address is already used by another account')
 user.name=data.name.strip();user.email=email;user.phone=data.phone.strip() if data.phone else None;db.commit();db.refresh(user)
 return {'user':user_payload(user)}
# Google OAuth routes are enabled only when secrets have been configured.
oauth=OAuth()
if os.getenv('GOOGLE_CLIENT_ID') and os.getenv('GOOGLE_CLIENT_SECRET'):
 oauth.register(name='google',client_id=os.getenv('GOOGLE_CLIENT_ID'),client_secret=os.getenv('GOOGLE_CLIENT_SECRET'),server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',client_kwargs={'scope':'openid email profile'})
@app.get('/api/auth/google/start')
async def google_start(request:Request):
 if not oauth.create_client('google'):raise HTTPException(503,'Configure GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET')
 return await oauth.google.authorize_redirect(request,os.getenv('GOOGLE_REDIRECT_URI',str(request.url_for('google_callback'))))
@app.get('/api/auth/google/callback',name='google_callback')
async def google_callback(request:Request,db:Session=Depends(get_db)):
 if not oauth.create_client('google'):raise HTTPException(503,'Google OAuth not configured')
 try:
  tok=await oauth.google.authorize_access_token(request);info=tok.get('userinfo') or await oauth.google.parse_id_token(request,tok)
 except Exception as e:raise HTTPException(401,'Google sign-in could not be verified') from e
 email=str(info.get('email','')).lower();sub=str(info.get('sub',''))
 if not email or info.get('email_verified') is False:raise HTTPException(401,'Google email is not verified')
 u=db.scalar(select(User).where(User.email==email))
 if not u:
  u=User(name=info.get('name') or email.split('@')[0],email=email,google_sub=sub,role='instructor');db.add(u);db.flush();ws=Workspace(name='My school',school_name='My school',owner_id=u.id);db.add(ws);db.flush();db.add(Membership(workspace_id=ws.id,user_id=u.id,role='owner'));db.commit()
 r=RedirectResponse(os.getenv('FRONTEND_URL','/'));r.set_cookie('brilliq_access',token_for(u),httponly=True,secure=os.getenv('COOKIE_SECURE','true' if IS_VERCEL else 'false').lower()=='true',samesite='lax',max_age=JWT_HOURS*3600);return r
@app.post('/api/auth/phone/start')
async def phone_start(phone:str=Form(...)):
 sid=os.getenv('TWILIO_VERIFY_SERVICE_SID');acct=os.getenv('TWILIO_ACCOUNT_SID');tok=os.getenv('TWILIO_AUTH_TOKEN')
 if not all([sid,acct,tok]):raise HTTPException(503,'Configure Twilio Verify credentials for phone OTP')
 async with httpx.AsyncClient(auth=(acct,tok),timeout=20) as c:r=await c.post(f'https://verify.twilio.com/v2/Services/{sid}/Verifications',data={'To':phone,'Channel':'sms'})
 if r.status_code>=400:raise HTTPException(502,'SMS provider error: '+r.text[:300])
 return {'status':'pending'}
@app.post('/api/auth/phone/verify')
async def phone_verify(phone:str=Form(...),code:str=Form(...),name:str=Form('Student'),db:Session=Depends(get_db)):
 sid=os.getenv('TWILIO_VERIFY_SERVICE_SID');acct=os.getenv('TWILIO_ACCOUNT_SID');tok=os.getenv('TWILIO_AUTH_TOKEN')
 if not all([sid,acct,tok]):raise HTTPException(503,'Phone OTP is not configured')
 async with httpx.AsyncClient(auth=(acct,tok),timeout=20) as c:r=await c.post(f'https://verify.twilio.com/v2/Services/{sid}/VerificationCheck',data={'To':phone,'Code':code})
 if r.status_code>=400 or r.json().get('status')!='approved':raise HTTPException(401,'Incorrect or expired code')
 u=db.scalar(select(User).where(User.phone==phone))
 if not u:
  u=User(name=name,email=re.sub(r'\D','',phone)+'@phone.brilliq.invalid',phone=phone,role='student');db.add(u);db.flush();ws=Workspace(name='Learner profile',owner_id=u.id);db.add(ws);db.flush();db.add(Membership(workspace_id=ws.id,user_id=u.id,role='owner'));db.commit()
 return {'access_token':token_for(u),'token_type':'bearer','user':user_payload(u)}
@app.get('/api/auth/config')
def auth_config():return {'google_oauth':bool(os.getenv('GOOGLE_CLIENT_ID') and os.getenv('GOOGLE_CLIENT_SECRET')),'database_configured':engine is not None,'phone_otp':bool(os.getenv('TWILIO_VERIFY_SERVICE_SID')),'email_password':True}
@app.post('/api/account/close')
def close_account(data:ConfirmCloseIn,user:User=Depends(get_user),db:Session=Depends(get_db)):
 if str(data.confirm_email).lower()!=user.email.lower():raise HTTPException(400,'Confirmation email must match the signed-in account')
 if user.password_hash and (not data.password or not pwd.verify(data.password,user.password_hash)):raise HTTPException(403,'Current password is required to close this account')
 original_email=user.email.lower();new_archives=set()
 # Archive content created by this user before removing their workspace membership.
 for q in db.scalars(select(Quiz).where(Quiz.owner_id==user.id)).all():
  if not is_archived(db,'quiz',q.id):db.add(ArchivedItem(workspace_id=q.workspace_id,entity_type='quiz',entity_id=q.id,archived_by=user.id));new_archives.add(('quiz',q.id))
 for m in db.scalars(select(Material).where(Material.owner_id==user.id)).all():
  if not is_archived(db,'material',m.id):db.add(ArchivedItem(workspace_id=m.workspace_id,entity_type='material',entity_id=m.id,archived_by=user.id));new_archives.add(('material',m.id))
 for c in db.scalars(select(ClassRoom).where(ClassRoom.created_by==user.id)).all():
  if not is_archived(db,'class',c.id):db.add(ArchivedItem(workspace_id=c.workspace_id,entity_type='class',entity_id=c.id,archived_by=user.id));new_archives.add(('class',c.id))
 # Transfer owned workspaces to an active collaborator where one exists.
 for ws in db.scalars(select(Workspace).where(Workspace.owner_id==user.id)).all():
  candidates=db.scalars(select(Membership).join(User,Membership.user_id==User.id).where(Membership.workspace_id==ws.id,Membership.user_id!=user.id,User.role!='closed').order_by(Membership.id)).all()
  if candidates:
   new_owner=candidates[0];ws.owner_id=new_owner.user_id;new_owner.role='owner'
 # Preserve collaborators' workspaces; archive every item in a workspace that this account owns.
 for ws in db.scalars(select(Workspace).where(Workspace.owner_id==user.id)).all():
  for kind,model in [('quiz',Quiz),('material',Material),('class',ClassRoom)]:
   for item in db.scalars(select(model).where(model.workspace_id==ws.id)).all():
    if (kind,item.id) not in new_archives and not is_archived(db,kind,item.id):db.add(ArchivedItem(workspace_id=ws.id,entity_type=kind,entity_id=item.id,archived_by=user.id));new_archives.add((kind,item.id))
 # Remove the account's learner-identifying information from attempts and certificates while retaining aggregate scores.
 owned_attempts=db.scalars(select(Attempt).where(Attempt.participant_user_id==user.id)).all()
 for a in owned_attempts:
  db.query(Dispute).filter(Dispute.attempt_id==a.id).delete(synchronize_session=False)
  a.participant_user_id=None;a.participant_name='Deleted learner';a.participant_email=f'deleted-{a.id}@privacy.brilliq.invalid';a.participant_phone=None
 for cert in db.scalars(select(Certificate).where(Certificate.student_email.ilike(original_email))).all():
  cert.student_name='Deleted learner';cert.student_email=f'deleted-certificate-{cert.id}@privacy.brilliq.invalid'
 db.query(JoinRequest).filter(JoinRequest.user_id==user.id).delete(synchronize_session=False)
 db.query(ClassEnrollment).filter(ClassEnrollment.user_id==user.id).delete(synchronize_session=False)
 db.query(Membership).filter(Membership.user_id==user.id).delete(synchronize_session=False)
 user.name='Closed account';user.email=f'closed-{user.id}@privacy.brilliq.invalid';user.phone=None;user.password_hash=None;user.google_sub=None;user.role='closed'
 db.commit()
 return {'closed':True,'message':'Account closed. Your created content is archived and learner-identifying details were removed from retained results.'}
@app.get('/api/integrations/status')
def integrations_status():
 return {'database':'postgres' if DB_URL.startswith('postgresql') else 'sqlite-development' if DB_URL.startswith('sqlite') else 'not-configured','storage':'supabase' if os.getenv('SUPABASE_URL') and os.getenv('SUPABASE_SERVICE_ROLE_KEY') else 'local-filesystem','question_generation':'ollama:'+os.getenv('OLLAMA_MODEL','') if os.getenv('OLLAMA_URL') and os.getenv('OLLAMA_MODEL') else 'offline-extractive','google_oauth':bool(os.getenv('GOOGLE_CLIENT_ID') and os.getenv('GOOGLE_CLIENT_SECRET')),'phone_otp':bool(os.getenv('TWILIO_VERIFY_SERVICE_SID')),'smtp':bool(os.getenv('SMTP_HOST') and os.getenv('SMTP_FROM')),'whatsapp_cloud':bool(os.getenv('WHATSAPP_ACCESS_TOKEN') and os.getenv('WHATSAPP_PHONE_NUMBER_ID') and os.getenv('WHATSAPP_TEMPLATE_NAME'))}
@app.post('/api/workspaces/{workspace_id}/archive/{entity_type}/{entity_id}')
def archive_workspace_item(workspace_id:int,entity_type:str,entity_id:int,user:User=Depends(get_user),db:Session=Depends(get_db)):
 workspace_for(db,user,workspace_id)
 model={'quiz':Quiz,'material':Material,'class':ClassRoom}.get(entity_type)
 if not model:raise HTTPException(404,'This item type cannot be archived')
 item=db.get(model,entity_id)
 if not item or item.workspace_id!=workspace_id:raise HTTPException(404,'Item not found')
 role=membership_role(db,workspace_id,user.id)
 creator_id=getattr(item,'owner_id',None)
 if entity_type=='class':creator_id=item.created_by # Legacy classes without creator metadata are owner-manageable only.
 if creator_id!=user.id and role!='owner':raise HTTPException(403,'Only the creator or a workspace owner can archive this item')
 if is_archived(db,entity_type,entity_id):raise HTTPException(409,'Item is already archived')
 entry=ArchivedItem(workspace_id=workspace_id,entity_type=entity_type,entity_id=entity_id,archived_by=user.id)
 db.add(entry);db.commit();db.refresh(entry)
 return {'id':entry.id,'entity_type':entity_type,'entity_id':entity_id,'archived':True}
@app.get('/api/workspaces/{workspace_id}/archive')
def list_archived_items(workspace_id:int,user:User=Depends(get_user),db:Session=Depends(get_db)):
 workspace_for(db,user,workspace_id);entries=db.scalars(select(ArchivedItem).where(ArchivedItem.workspace_id==workspace_id).order_by(ArchivedItem.archived_at.desc())).all()
 return [{'id':e.id,'entity_type':e.entity_type,'entity_id':e.entity_id,'title':archive_title(db,e),'archived_at':e.archived_at.isoformat()} for e in entries]
@app.post('/api/workspaces/{workspace_id}/restore-archived/{archive_id}')
def restore_archived_item(workspace_id:int,archive_id:int,user:User=Depends(get_user),db:Session=Depends(get_db)):
 workspace_for(db,user,workspace_id);entry=db.get(ArchivedItem,archive_id)
 if not entry or entry.workspace_id!=workspace_id:raise HTTPException(404,'Archived item not found')
 if entry.archived_by!=user.id and membership_role(db,workspace_id,user.id)!='owner':raise HTTPException(403,'Only the archiver or a workspace owner can restore this item')
 title=archive_title(db,entry);db.delete(entry);db.commit();return {'restored':True,'entity_type':entry.entity_type,'entity_id':entry.entity_id,'title':title}
@app.post('/api/workspaces/{workspace_id}/email/test')
def test_email(workspace_id:int,user:User=Depends(get_user),db:Session=Depends(get_db)):
 workspace_for(db,user,workspace_id);send_email(user.email,'Brill IQ email configuration test','Your Brill IQ SMTP integration is ready.');return {'sent':True,'to':user.email}
@app.get('/api/workspaces')
def workspaces(user:User=Depends(get_user),db:Session=Depends(get_db)):
 ms=db.scalars(select(Membership).where(Membership.user_id==user.id)).all();return [{'id':m.workspace_id,'name':db.get(Workspace,m.workspace_id).name,'role':m.role} for m in ms]
@app.post('/api/workspaces')
def create_workspace(data:WorkspaceIn,user:User=Depends(get_user),db:Session=Depends(get_db)):
 ws=Workspace(name=data.name,school_name=data.school_name or data.name,owner_id=user.id);db.add(ws);db.flush();db.add(Membership(workspace_id=ws.id,user_id=user.id,role='owner'));db.commit();db.refresh(ws);return {'id':ws.id,'name':ws.name}
@app.post('/api/workspaces/{workspace_id}/classes')
def create_class(workspace_id:int,data:ClassIn,user:User=Depends(get_user),db:Session=Depends(get_db)):
 ws=workspace_for(db,user,workspace_id)
 if data.join_policy not in {'open','approval'}:raise HTTPException(422,'join_policy must be open or approval')
 c=ClassRoom(workspace_id=ws.id,created_by=user.id,title=data.title,join_policy=data.join_policy);db.add(c);db.commit();db.refresh(c);return {'id':c.id,'title':c.title,'join_code':c.join_code,'join_url':'/join/'+c.join_code,'join_policy':c.join_policy}
@app.get('/api/workspaces/{workspace_id}/classes')
def list_classes(workspace_id:int,user:User=Depends(get_user),db:Session=Depends(get_db)):
 workspace_for(db,user,workspace_id);rows=db.scalars(select(ClassRoom).where(ClassRoom.workspace_id==workspace_id).order_by(ClassRoom.id.desc())).all()
 return [{'id':c.id,'title':c.title,'join_code':c.join_code,'join_policy':c.join_policy,'join_url':'/join/'+c.join_code} for c in rows if not is_archived(db,'class',c.id)]
@app.patch('/api/classes/{class_id}/policy')
def update_class_policy(class_id:int,policy:str=Query(...,pattern='^(open|approval)$'),user:User=Depends(get_user),db:Session=Depends(get_db)):
 c=db.get(ClassRoom,class_id)
 if not c or is_archived(db,'class',class_id):raise HTTPException(404,'Class not found')
 workspace_for(db,user,c.workspace_id);c.join_policy=policy;db.commit();return {'id':c.id,'join_policy':c.join_policy}
@app.get('/api/workspaces/{workspace_id}/join-requests')
def list_join_requests(workspace_id:int,user:User=Depends(get_user),db:Session=Depends(get_db)):
 workspace_for(db,user,workspace_id);rows=db.scalars(select(JoinRequest).join(ClassRoom).where(ClassRoom.workspace_id==workspace_id,JoinRequest.status=='pending')).all()
 return [{'id':r.id,'class_id':r.class_id,'class_title':db.get(ClassRoom,r.class_id).title,'student':db.get(User,r.user_id).name,'email':db.get(User,r.user_id).email,'status':r.status} for r in rows]
@app.patch('/api/classes/{class_id}/join-requests/{request_id}')
def decide_join(class_id:int,request_id:int,status:str=Query(...,pattern='^(approved|rejected)$'),user:User=Depends(get_user),db:Session=Depends(get_db)):
 c=db.get(ClassRoom,class_id);r=db.get(JoinRequest,request_id)
 if not c or not r or r.class_id!=class_id:raise HTTPException(404,'Join request not found')
 workspace_for(db,user,c.workspace_id);r.status=status
 if status=='approved' and not db.scalar(select(ClassEnrollment).where(ClassEnrollment.class_id==class_id,ClassEnrollment.user_id==r.user_id)):db.add(ClassEnrollment(class_id=class_id,user_id=r.user_id))
 db.commit();return {'id':r.id,'status':r.status}
@app.post('/api/classes/{code}/join')
def join_class(code:str,user:User=Depends(get_user),db:Session=Depends(get_db)):
 c=db.scalar(select(ClassRoom).where(ClassRoom.join_code==code))
 if not c or is_archived(db,'class',c.id):raise HTTPException(404,'Class link reset or invalid')
 status='approved' if c.join_policy=='open' else 'pending';req=JoinRequest(class_id=c.id,user_id=user.id,status=status);db.add(req)
 if status=='approved' and not db.scalar(select(ClassEnrollment).where(ClassEnrollment.class_id==c.id,ClassEnrollment.user_id==user.id)):db.add(ClassEnrollment(class_id=c.id,user_id=user.id))
 db.commit();return {'status':status}
@app.post('/api/classes/{class_id}/reset-link')
def reset_link(class_id:int,user:User=Depends(get_user),db:Session=Depends(get_db)):
 c=db.get(ClassRoom,class_id)
 if not c or is_archived(db,'class',class_id):raise HTTPException(404,'Class not found')
 workspace_for(db,user,c.workspace_id);c.join_code=secrets.token_urlsafe(9);db.commit();return {'join_code':c.join_code,'join_url':'/join/'+c.join_code}
@app.post('/api/materials/upload')
async def upload_material(file:UploadFile=File(...),workspace_id:Optional[int]=Form(None),user:User=Depends(get_user),db:Session=Depends(get_db)):
 ws=workspace_for(db,user,workspace_id);data=await file.read(MAX_BYTES+1)
 if len(data)>MAX_BYTES:raise HTTPException(413,'Upload exceeds configured file size limit')
 text,sections,warnings=extract_file(file.filename or 'upload',data)
 if not text.strip():raise HTTPException(422,'No selectable text found. Scanned PDFs need OCR.')
 key=put_storage(file.filename or 'upload',data);m=Material(workspace_id=ws.id,owner_id=user.id,filename=Path(file.filename or 'upload').name,mime_type=file.content_type or 'application/octet-stream',object_key=key,extracted_text=text,sections=sections,warnings=warnings);db.add(m);db.commit();db.refresh(m)
 return {'id':m.id,'filename':m.filename,'chars_extracted':len(text),'sections':sections,'warnings':warnings,'color_coded_answer_runs':sum(bool(x.get('color_marked')) for x in sections)}
@app.get('/api/materials')
def list_materials(workspace_id:Optional[int]=None,user:User=Depends(get_user),db:Session=Depends(get_db)):
 ws=workspace_for(db,user,workspace_id);rows=db.scalars(select(Material).where(Material.workspace_id==ws.id).order_by(Material.id.desc())).all();return [{'id':x.id,'filename':x.filename,'chars_extracted':len(x.extracted_text),'sections_count':len(x.sections or []),'warnings':x.warnings} for x in rows if not is_archived(db,'material',x.id)]
@app.post('/api/materials/{material_id}/generate')
def generate_material(material_id:int,limit:int=Query(12,ge=1,le=40),workspace_id:Optional[int]=None,user:User=Depends(get_user),db:Session=Depends(get_db)):
 ws=workspace_for(db,user,workspace_id);m=db.get(Material,material_id)
 if not m or m.workspace_id!=ws.id or is_archived(db,'material',m.id):raise HTTPException(404,'Material not found')
 # Optional Ollama integration; extractive generation always remains available offline.
 generated=None;provider='extractive-open'
 ollama=os.getenv('OLLAMA_URL');model=os.getenv('OLLAMA_MODEL')
 if ollama and model:
  source='\n'.join(f"[{s.get('reference')}] {s.get('text')}" for s in m.sections)[:24000]
  prompt=f'Create up to {limit} accurate multiple-choice questions from ONLY this source. Return JSON array with prompt, options (4), correct (indices), explanation, source_ref. Use multiple correct only when warranted. Do not invent facts. Source:\n{source}'
  try:
   with httpx.Client(timeout=150) as c:r=c.post(ollama.rstrip('/')+'/api/generate',json={'model':model,'prompt':prompt,'format':'json','stream':False});r.raise_for_status();data=json.loads(r.json().get('response','[]'));data=data.get('questions',[]) if isinstance(data,dict) else data
   generated=[{'id':f'ai-{i+1}','prompt':x['prompt'],'type':'multiple_choice','options':x['options'],'correct':x['correct'],'multi_select':len(x['correct'])>1,'explanation':x.get('explanation',''),'source_ref':x.get('source_ref',''),'suggested_format':classify_answer(x['prompt'],x['correct'])} for i,x in enumerate(data[:limit]) if len(x.get('options',[]))>=2 and x.get('correct')]
   if generated:provider='ollama:'+model
  except Exception:generated=None
 if not generated:generated=generate_questions(m.extracted_text,m.sections or [],limit)
 return {'material_id':m.id,'filename':m.filename,'generator':provider,'questions':generated,'review_note':'Review every generated answer before publishing.'}
@app.get('/api/quizzes')
def list_quizzes(workspace_id:Optional[int]=None,user:User=Depends(get_user),db:Session=Depends(get_db)):
 ws=workspace_for(db,user,workspace_id);rows=db.scalars(select(Quiz).where(Quiz.workspace_id==ws.id).order_by(Quiz.updated_at.desc())).all();return [quiz_summary(db,q) for q in rows if not is_archived(db,'quiz',q.id)]
def quiz_summary(db,q):return {'id':q.id,'title':q.title,'slug':q.slug,'description':q.description,'class_id':q.class_id,'question_count':len(q.questions or []),'published':q.published,'settings':q.settings,'attempt_count':len(db.scalars(select(Attempt.id).where(Attempt.quiz_id==q.id)).all())}
@app.post('/api/quizzes')
def create_quiz(data:QuizIn,workspace_id:Optional[int]=None,user:User=Depends(get_user),db:Session=Depends(get_db)):
 ws=workspace_for(db,user,workspace_id);questions=[normalize_question(q.model_dump()) for q in data.questions];base=re.sub(r'[^a-z0-9]+','-',data.title.lower()).strip('-') or 'quiz';slug=base+'-'+secrets.token_hex(3)
 q=Quiz(workspace_id=ws.id,class_id=data.class_id,owner_id=user.id,title=data.title.strip(),slug=slug,description=data.description,questions=questions,source_ids=data.source_material_ids,settings=data.settings,allowed_emails=[str(x).lower() for x in data.allowed_emails],published=data.published);db.add(q);db.commit();db.refresh(q);return {**quiz_summary(db,q),'share_url':f"{os.getenv('PUBLIC_APP_URL','')}/?take={slug}"}
@app.put('/api/quizzes/{quiz_id}')
def update_quiz(quiz_id:int,data:QuizIn,user:User=Depends(get_user),db:Session=Depends(get_db)):
 q=db.get(Quiz,quiz_id)
 if not q or is_archived(db,'quiz',quiz_id) or not can_edit(db,q,user):raise HTTPException(404,'Quiz not found')
 q.title=data.title;q.description=data.description;q.class_id=data.class_id;q.questions=[normalize_question(x.model_dump()) for x in data.questions];q.settings=data.settings;q.allowed_emails=[str(x).lower() for x in data.allowed_emails];q.source_ids=data.source_material_ids;q.published=data.published;q.updated_at=utcnow();db.commit();db.refresh(q);return quiz_summary(db,q)
@app.get('/api/quizzes/{slug}')
def get_public_quiz(slug:str,db:Session=Depends(get_db)):
 q=find_quiz(db,slug);check_window(q);return public_quiz(q)
@app.post('/api/quizzes/{slug}/attempts')
def start_attempt(slug:str,data:AttemptStart,db:Session=Depends(get_db)):
 q=find_quiz(db,slug);check_window(q);email=str(data.email).lower()
 if q.allowed_emails and email not in [x.lower() for x in q.allowed_emails]:raise HTTPException(403,'This quiz is restricted to approved email addresses')
 order=list(range(len(q.questions)))
 if (q.settings or {}).get('shuffle_questions',True):random.SystemRandom().shuffle(order)
 a=Attempt(quiz_id=q.id,participant_name=data.name,participant_email=email,participant_phone=data.phone,question_order=order,answers=[None]*len(order));db.add(a);db.commit();db.refresh(a)
 return {'attempt_id':a.id,'questions':[{'id':q.questions[i]['id'],'prompt':q.questions[i]['prompt'],'options':q.questions[i]['options'],'multi_select':q.questions[i].get('multi_select',False),'type':q.questions[i].get('type')} for i in order],'started_at':a.started_at,'duration_seconds':(q.settings or {}).get('duration_seconds'),'per_question_seconds':(q.settings or {}).get('per_question_seconds'),'auto_submit_at':(q.settings or {}).get('closes_at')}
@app.post('/api/attempts/{attempt_id}/submit')
def submit_attempt(attempt_id:int,data:AttemptSubmit,db:Session=Depends(get_db)):
 a=db.get(Attempt,attempt_id)
 if not a or a.status!='in_progress':raise HTTPException(404,'Active attempt not found')
 q=db.get(Quiz,a.quiz_id);s=q.settings or {};now=utcnow()
 if s.get('closes_at'):
  close=datetime.fromisoformat(s['closes_at'].replace('Z','+00:00'))
  if close.tzinfo is None:close=close.replace(tzinfo=timezone.utc)
  if now>close+timedelta(seconds=30):raise HTTPException(410,'Quiz deadline passed')
 if len(data.answers)>len(a.question_order):raise HTTPException(422,'Too many answers')
 given=data.answers+[None]*(len(a.question_order)-len(data.answers));report=[];score=0
 for n,src in enumerate(a.question_order):
  item=q.questions[src];answer=given[n];chosen=sorted(answer if isinstance(answer,list) else ([] if answer is None else [answer]));correct=sorted(item['correct']);ok=chosen==correct;score+=int(ok);report.append({'question_id':item['id'],'prompt':item['prompt'],'your_answer':chosen,'correct_answer':correct,'is_correct':ok,'explanation':item.get('explanation',''),'source_ref':item.get('source_ref')})
 pct=round(100*score/max(len(q.questions),1),2);a.answers=given;a.score=pct;a.elapsed_ms=data.elapsed_ms;a.status='submitted';a.submitted_at=now;db.commit()
 release=s.get('release_results','immediate');close_at=s.get('closes_at');release_at=None
 if release=='close' and close_at:
  release_at=datetime.fromisoformat(close_at.replace('Z','+00:00'))
  if release_at.tzinfo is None:release_at=release_at.replace(tzinfo=timezone.utc)
 elif release=='hours':release_at=now+timedelta(hours=int(s.get('delay_hours',24)))
 hide=release=='hours' or (release=='close' and release_at and now<release_at)
 email_job_id=None
 if s.get('email_results',False):
  job=EmailJob(attempt_id=a.id,scheduled_at=release_at or now,status='pending');db.add(job);db.commit();db.refresh(job);email_job_id=job.id
  scheduled=job.scheduled_at if job.scheduled_at.tzinfo else job.scheduled_at.replace(tzinfo=timezone.utc)
  if scheduled<=now:
   try:send_attempt_email(db,a,q);job.status='sent';db.commit()
   except Exception as exc:job.last_error=str(exc)[:1000];db.commit()
 return {'attempt_id':a.id,'submitted':True,'score_percent':None if hide else pct,'correct_count':None if hide else score,'total':len(q.questions),'passed':None if hide else pct>=float(s.get('pass_mark',0)),'result_held':bool(hide),'release_at':release_at.isoformat() if release_at else None,'report':report if s.get('show_detailed_report',True) and not hide else None,'show_leaderboard':s.get('show_leaderboard',True) and not hide,'custom_message':s.get('custom_message',''),'email_job_id':email_job_id}
@app.get('/api/quizzes/{slug}/leaderboard')
def leaderboard(slug:str,limit:int=Query(100,ge=1,le=500),db:Session=Depends(get_db)):
 q=find_quiz(db,slug);rows=db.scalars(select(Attempt).where(Attempt.quiz_id==q.id,Attempt.status=='submitted').order_by(Attempt.score.desc(),Attempt.elapsed_ms.asc()).limit(limit)).all();return [{'rank':i+1,'name':a.participant_name,'score_percent':a.score,'elapsed_ms':a.elapsed_ms,'passed':(a.score or 0)>=float((q.settings or {}).get('pass_mark',0))} for i,a in enumerate(rows)]
@app.post('/api/attempts/{attempt_id}/disputes')
def dispute(attempt_id:int,data:DisputeIn,user:User=Depends(get_user),db:Session=Depends(get_db)):
 a=db.get(Attempt,attempt_id)
 if not a or a.status!='submitted':raise HTTPException(404,'Submitted attempt not found')
 if a.participant_email.lower()!=user.email.lower():raise HTTPException(403,'Only the participant can dispute their own mark')
 q=db.get(Quiz,a.quiz_id)
 if data.question_id not in {x['id'] for x in q.questions}:raise HTTPException(404,'Question not found')
 d=Dispute(attempt_id=a.id,question_id=data.question_id,reason=data.reason);db.add(d);db.commit();db.refresh(d);return {'id':d.id,'status':d.status}
@app.get('/api/review/disputes')
def disputes(user:User=Depends(get_user),db:Session=Depends(get_db),workspace_id:Optional[int]=None):
 ws=workspace_for(db,user,workspace_id);rows=db.scalars(select(Dispute).join(Attempt).join(Quiz).where(Quiz.workspace_id==ws.id)).all();return [{'id':d.id,'attempt_id':d.attempt_id,'question_id':d.question_id,'reason':d.reason,'status':d.status,'student':db.get(Attempt,d.attempt_id).participant_name} for d in rows]
@app.patch('/api/review/disputes/{dispute_id}')
def review_dispute(dispute_id:int,data:ReviewIn,user:User=Depends(get_user),db:Session=Depends(get_db)):
 d=db.get(Dispute,dispute_id)
 if not d:raise HTTPException(404,'Dispute not found')
 a=db.get(Attempt,d.attempt_id);q=db.get(Quiz,a.quiz_id)
 if not can_edit(db,q,user):raise HTTPException(403,'Instructor permissions required')
 d.status=data.status;d.reviewer_note=data.reviewer_note
 if data.award_credit:a.score=min(100,(a.score or 0)+100/max(len(q.questions),1))
 db.commit();return {'id':d.id,'status':d.status,'score_percent':a.score}
def send_attempt_email(db,a,q):
 report=[]
 for i,src in enumerate(a.question_order):
  item=q.questions[src];answer=a.answers[i] if i<len(a.answers) else None;chosen=answer if isinstance(answer,list) else ([] if answer is None else [answer]);correct=item.get('correct',[])
  report.append(f"{i+1}. {item['prompt']}\nYour answer: {', '.join(item['options'][j] for j in chosen if isinstance(j,int) and j<len(item['options'])) or 'Not answered'}\nResult: {'Correct' if sorted(chosen)==sorted(correct) else 'Review'}\nExplanation: {item.get('explanation','')}\nSource: {item.get('source_ref') or 'No source reference'}")
 body=f"Hello {a.participant_name},\n\nYour result for {q.title}: {a.score:.1f}% ({'passed' if (a.score or 0)>=float((q.settings or {}).get('pass_mark',0)) else 'not passed'}).\n\n"+'\n\n'.join(report)
 send_email(a.participant_email,'Brill IQ results: '+q.title,body)
@app.get('/api/workspaces/{workspace_id}/attempts')
def instructor_attempts(workspace_id:int,quiz_id:Optional[int]=None,user:User=Depends(get_user),db:Session=Depends(get_db)):
 ws=workspace_for(db,user,workspace_id);query=select(Attempt).join(Quiz).where(Quiz.workspace_id==ws.id)
 if quiz_id:query=query.where(Attempt.quiz_id==quiz_id)
 rows=db.scalars(query.order_by(Attempt.submitted_at.desc())).all()
 return [{'id':a.id,'quiz_id':a.quiz_id,'quiz_title':db.get(Quiz,a.quiz_id).title,'student_name':a.participant_name,'email':a.participant_email,'score_percent':a.score,'elapsed_ms':a.elapsed_ms,'status':a.status,'submitted_at':a.submitted_at} for a in rows]
@app.post('/api/internal/process-email-queue')
def process_email_queue(request:Request,limit:int=Query(100,ge=1,le=500),db:Session=Depends(get_db)):
 secret=os.getenv('CRON_SECRET')
 if not secret or request.headers.get('Authorization')!='Bearer '+secret:raise HTTPException(401,'Cron authorization failed')
 jobs=db.scalars(select(EmailJob).where(EmailJob.status=='pending',EmailJob.scheduled_at<=utcnow()).order_by(EmailJob.scheduled_at).limit(limit)).all();sent=0
 for job in jobs:
  a=db.get(Attempt,job.attempt_id);q=db.get(Quiz,a.quiz_id)
  try:send_attempt_email(db,a,q);job.status='sent';job.last_error=None;sent+=1
  except Exception as exc:job.last_error=str(exc)[:1000]
 db.commit();return {'checked':len(jobs),'sent':sent,'remaining':len(jobs)-sent}
@app.post('/api/workspaces/{workspace_id}/reports/{attempt_id}/email')
def email_report(workspace_id:int,attempt_id:int,user:User=Depends(get_user),db:Session=Depends(get_db)):
 ws=workspace_for(db,user,workspace_id);a=db.get(Attempt,attempt_id)
 if not a:raise HTTPException(404,'Attempt not found')
 q=db.get(Quiz,a.quiz_id)
 if q.workspace_id!=ws.id:raise HTTPException(404,'Attempt not found')
 body=f"Hello {a.participant_name},\nYour score in {q.title}: {a.score}%\n\n"+'\n'.join(f"{x['prompt']}\nExplanation: {x.get('explanation','')}\nSource: {x.get('source_ref','')}" for x in q.questions);send_email(a.participant_email,'Brill IQ results: '+q.title,body);return {'sent':True,'to':a.participant_email}
@app.post('/api/workspaces/{workspace_id}/certificates')
def issue_certificate(workspace_id:int,data:CertificateIn,user:User=Depends(get_user),db:Session=Depends(get_db)):
 ws=workspace_for(db,user,workspace_id);name=data.student_name;email=str(data.student_email)
 if data.attempt_id:
  a=db.get(Attempt,data.attempt_id)
  if not a or db.get(Quiz,a.quiz_id).workspace_id!=ws.id:raise HTTPException(404,'Attempt not found')
  q=db.get(Quiz,a.quiz_id)
  if (a.score or 0)<float((q.settings or {}).get('pass_mark',0)):raise HTTPException(422,'Learner has not met the pass mark')
  name=a.participant_name;email=a.participant_email
 c=Certificate(workspace_id=ws.id,attempt_id=data.attempt_id,student_name=name,student_email=email,school_name=data.school_name,course_name=data.course_name,completion_date=data.completion_date);db.add(c);db.commit();db.refresh(c);return {'id':c.id,'student_name':c.student_name,'student_email':c.student_email,'public_token':c.token,'certificate_url':os.getenv('PUBLIC_APP_URL','')+'/api/certificates/public/'+c.token}
@app.post('/api/certificates/{cert_id}/email')
def certificate_email(cert_id:int,user:User=Depends(get_user),db:Session=Depends(get_db)):
 c=db.get(Certificate,cert_id)
 if not c:raise HTTPException(404,'Certificate not found')
 workspace_for(db,user,c.workspace_id);link=os.getenv('PUBLIC_APP_URL','')+'/api/certificates/public/'+c.token;send_email(c.student_email,'Certificate from '+c.school_name,f'Congratulations {c.student_name}!\nCompleted {c.course_name} on {c.completion_date}.\n{link}');return {'sent':True}
@app.post('/api/certificates/{cert_id}/whatsapp')
async def certificate_whatsapp(cert_id:int,user:User=Depends(get_user),db:Session=Depends(get_db)):
 c=db.get(Certificate,cert_id)
 if not c:raise HTTPException(404,'Certificate not found')
 workspace_for(db,user,c.workspace_id)
 if not c.attempt_id:raise HTTPException(422,'A verified participant phone is required')
 a=db.get(Attempt,c.attempt_id)
 if not a.participant_phone:raise HTTPException(422,'No participant phone is recorded')
 link=os.getenv('PUBLIC_APP_URL','')+'/api/certificates/public/'+c.token;return {'sent':True,'provider':await whatsapp_send(a.participant_phone,[c.student_name,c.course_name,link])}
@app.get('/api/certificates/public/{token}')
def public_certificate(token:str,db:Session=Depends(get_db)):
 c=db.scalar(select(Certificate).where(Certificate.token==token))
 if not c:raise HTTPException(404,'Certificate not found')
 return {'student_name':c.student_name,'school_name':c.school_name,'course_name':c.course_name,'completion_date':c.completion_date}
@app.get('/join/{code}',include_in_schema=False)
def join_page(code:str):return FileResponse(ROOT/'index.html')
@app.get('/',include_in_schema=False)
def home():return FileResponse(ROOT/'index.html')
@app.get('/{asset:path}',include_in_schema=False)
def assets(asset:str):
 p=(ROOT/asset).resolve()
 if ROOT not in p.parents or not p.is_file():raise HTTPException(404,'Not found')
 return FileResponse(p)
