from pydantic import BaseModel,ConfigDict
class ProjectCreate(BaseModel): name:str; description:str=''; genre:str=''; rules:str=''; episode_goal:int=500; style_guide:str=''; language:str='ja'; author:str=''
class ProjectOut(ProjectCreate): id:int; source_project_id:int|None=None; model_config=ConfigDict(from_attributes=True)
class ProjectUpdate(BaseModel): name:str|None=None; description:str|None=None; genre:str|None=None; rules:str|None=None; episode_goal:int|None=None; style_guide:str|None=None; language:str|None=None; author:str|None=None
class PublishingIO(BaseModel): title:str=''; subtitle:str=''; author:str=''; description:str=''; keywords:list[str]=[]; category:str=''; adult:bool=False; age_min:str=''; age_max:str=''
class AiEntitiesRequest(BaseModel): kind:str; count:int=10
class StyleGuideOut(BaseModel): style_guide:str
class StyleGuideGenerateRequest(BaseModel): category:str=''; detail:str=''
class ProofreadDiff(BaseModel): original:str; suggested:str; reason:str=''
class ProofreadResult(BaseModel): diffs:list[ProofreadDiff]
# content lets the caller check unsaved editor content instead of what's in
# the database — the write screen sends its current (possibly-unsaved)
# textarea value here so 校正 always reflects what's on screen, not the
# last-saved content.
class ProofreadRequest(BaseModel): content:str|None=None
class EpisodeCreate(BaseModel): number:int; title:str; summary:str=''; content:str=''; chapter:str=''
class EpisodeOut(EpisodeCreate): id:int; project_id:int; updated_at:object; model_config=ConfigDict(from_attributes=True)
class EpisodeUpdate(BaseModel): title:str|None=None; summary:str|None=None; content:str|None=None; chapter:str|None=None
class EpisodeSaveOut(EpisodeOut): warnings:list[str]=[]
class EpisodeBulkDeleteRequest(BaseModel): episode_ids:list[int]
class EpisodeSwapRequest(BaseModel): episode_a:int; episode_b:int
class EpisodeInsertRequest(BaseModel): after_number:int=0; title:str=''
class EpisodeListResult(BaseModel): episodes:list[EpisodeOut]; episode_id:int|None=None
class EpisodeBulkDeleteResult(BaseModel): deleted_count:int; renumbered_count:int; episodes:list[EpisodeOut]
class CharacterCreate(BaseModel): name:str; role:str=''; personality:str=''; speech_style:str=''; goal:str=''; status:str='alive'; description:str=''
class CharacterOut(CharacterCreate): id:int; project_id:int; model_config=ConfigDict(from_attributes=True)
class CharacterUpdate(BaseModel): name:str|None=None; role:str|None=None; personality:str|None=None; speech_style:str|None=None; goal:str|None=None; status:str|None=None; description:str|None=None
class WorldCreate(BaseModel): name:str; entity_type:str='setting'; description:str=''; rules:str=''; location:str=''; era:str=''
class WorldOut(WorldCreate): id:int; project_id:int; model_config=ConfigDict(from_attributes=True)
class WorldUpdate(BaseModel): name:str|None=None; entity_type:str|None=None; description:str|None=None; rules:str|None=None; location:str|None=None; era:str|None=None
class PlotCreate(BaseModel): title:str; plot_type:str='arc'; status:str='planned'; start_episode:int|None=None; end_episode:int|None=None; objective:str=''; conflict:str=''; resolution:str=''
class PlotOut(PlotCreate): id:int; project_id:int; model_config=ConfigDict(from_attributes=True)
class PlotUpdate(BaseModel): title:str|None=None; plot_type:str|None=None; status:str|None=None; start_episode:int|None=None; end_episode:int|None=None; objective:str|None=None; conflict:str|None=None; resolution:str|None=None
class ForeshadowCreate(BaseModel): title:str; description:str=''; setup_episode:int|None=None; payoff_episode:int|None=None; status:str='open'
class ForeshadowOut(ForeshadowCreate): id:int; project_id:int; model_config=ConfigDict(from_attributes=True)
class ForeshadowUpdate(BaseModel): title:str|None=None; description:str|None=None; setup_episode:int|None=None; payoff_episode:int|None=None; status:str|None=None
class TimelineCreate(BaseModel): episode_number:int; title:str; world_time:str=''; description:str=''
class TimelineOut(TimelineCreate): id:int; project_id:int; model_config=ConfigDict(from_attributes=True)
class TimelineUpdate(BaseModel): episode_number:int|None=None; title:str|None=None; world_time:str|None=None; description:str|None=None
class CharacterRelationCreate(BaseModel): from_character_id:int; to_character_id:int; relation_type:str='関係'; strength:int=1; description:str=''
class CharacterRelationOut(CharacterRelationCreate): id:int; project_id:int; model_config=ConfigDict(from_attributes=True)
class WorldRelationCreate(BaseModel): from_world_id:int; to_world_id:int; relation_type:str='関連'; strength:int=1; description:str=''
class WorldRelationOut(WorldRelationCreate): id:int; project_id:int; model_config=ConfigDict(from_attributes=True)
class AIGenerate(BaseModel): project_id:int; episode_id:int|None=None; instruction:str=''; mode:str='continue'; rag_limit:int=6
class RagIndex(BaseModel): project_id:int
class RagSearch(BaseModel): project_id:int; query:str; limit:int=8
class RagSearchAll(BaseModel): query:str; limit:int=8
class PasswordChangeRequest(BaseModel): current_password:str; new_password:str
class ForgotPasswordRequest(BaseModel): email:str
class ResetPasswordRequest(BaseModel): token:str; new_password:str
class UserCreate(BaseModel): username:str; password:str; is_admin:bool=False; email:str|None=None
class UserOut(BaseModel):
    id:int; username:str; email:str|None; is_admin:bool; is_active:bool
    model_config=ConfigDict(from_attributes=True)
class CharacterStateOut(BaseModel):
    id:int; project_id:int; character_id:int; episode_id:int|None; episode_number:int; status:str; location:str; emotion:str; health:str; goal:str; knowledge:str; notes:str
    model_config=ConfigDict(from_attributes=True)
class ContinuityIssueOut(BaseModel):
    id:int; project_id:int; episode_number:int|None; issue_type:str; severity:str; message:str; evidence:str; suggestion:str; status:str; model:str
    model_config=ConfigDict(from_attributes=True)
class ContinuityCheck(BaseModel):
    project_id:int; episode_id:int|None=None
class ReflectEntitiesRequest(BaseModel):
    kind:str='all'  # characters | plots | foreshadowings | all
class GraphNode(BaseModel):
    id:int; label:str; node_type:str; meta:dict={}
class GraphEdge(BaseModel):
    source:int; target:int; label:str=''; weight:int=1; meta:dict={}
class GraphOut(BaseModel):
    nodes:list[GraphNode]; edges:list[GraphEdge]

class TwinOut(BaseModel):
    project: dict
    metrics: dict
    health: dict
    characters: GraphOut
    world: GraphOut
    timeline: GraphOut
    recent_states: list[dict]
    continuity: dict
    active_plots: list[dict]
    open_foreshadowings: list[dict]


class AutoWriteStart(BaseModel):
    project_id:int
    start_episode:int=1
    end_episode:int=500
    writer_model:str|None=None
    controller_model:str|None=None
    premise:str=''
    overwrite:bool=False

class AutoWriteJobOut(BaseModel):
    id:int; project_id:int; start_episode:int; end_episode:int; current_episode:int; status:str; writer_model:str; controller_model:str; last_message:str; created_at:object; updated_at:object
    progress_percent:float=0
    completed_episodes:int=0
    total_episodes:int=0
    current_phase:str='queued'
    series_planned:bool=False
    arcs_planned:int=0
    mini_arcs_planned:int=0
    episodes_planned:int=0
    episodes_written:int=0
    model_config=ConfigDict(from_attributes=True)

class PlanGenerate(BaseModel):
    project_id:int
    premise:str=''
    arc_number:int|None=None
    mini_arc_number:int|None=None
    episode_number:int|None=None

class PlanOut(BaseModel):
    id:int; project_id:int; title:str=''; content:str; status:str; model:str
    model_config=ConfigDict(from_attributes=True)

class EpisodeRevisionListOut(BaseModel):
    id:int; title:str; summary:str; created_at:object
    model_config=ConfigDict(from_attributes=True)

class EpisodeRevisionOut(EpisodeRevisionListOut):
    content:str

class ChatMessageCreate(BaseModel): content:str
class ChatMessageOut(BaseModel):
    id:int; project_id:int; role:str; content:str; created_at:object
    model_config=ConfigDict(from_attributes=True)

class ImportJobOut(BaseModel):
    id:int; project_id:int|None; mode:str; source_filename:str; status:str
    total_episodes:int; processed_episodes:int; created_episodes:int; updated_episodes:int
    last_message:str; created_at:object; updated_at:object
    progress_percent:float=0
    model_config=ConfigDict(from_attributes=True)

class ConnectionTestRequest(BaseModel):
    target:str # 'database' | 'qdrant' | 'ollama' | 'controller_ollama'
    url:str|None=None # ignored for 'database'; tests whatever value the form currently holds, saved or not
    model:str|None=None # 'ollama' / 'controller_ollama' only — checks the model is pulled, not just reachable

class ConnectionTestResult(BaseModel):
    ok:bool; message:str; latency_ms:int

class BackupResult(BaseModel):
    timestamp:str
    postgres_ok:bool; postgres_error:str
    qdrant_ok:bool; qdrant_error:str
    duration_seconds:float

class BackupListEntry(BaseModel):
    timestamp:str; has_postgres:bool; has_qdrant:bool; size_bytes:int

class BackupStatusOut(BaseModel):
    enabled:bool; interval_seconds:int; retention_count:int; backup_dir:str
    backups:list[BackupListEntry]

class SystemSettingsOut(BaseModel):
    database_url_masked:str
    qdrant_url:str; qdrant_url_is_override:bool
    ollama_url:str; ollama_url_is_override:bool
    ollama_model:str; ollama_model_is_override:bool
    ollama_embed_model:str; ollama_embed_model_is_override:bool
    controller_ollama_url:str; controller_ollama_url_is_override:bool
    controller_ollama_model:str; controller_ollama_model_is_override:bool
    translator_ollama_url:str; translator_ollama_url_is_override:bool
    translator_ollama_model:str; translator_ollama_model_is_override:bool
    translator_pool:list[dict]=[]  # the translation LLMs (empty = the single setting above / the Controller)
    cors_origins:str # read-only — env/.env only, see models.RuntimeConfig
    # True when an API key is stored (key itself is never returned, only the flag).
    ollama_api_key_is_set:bool=False
    controller_ollama_api_key_is_set:bool=False
    updated_at:object|None=None

class TextSearchMatch(BaseModel):
    episode_id:int; number:int; title:str; count:int; snippets:list[str]

class TextSearchResult(BaseModel):
    matches:list[TextSearchMatch]; total_matches:int

class TextReplaceRequest(BaseModel):
    query:str; replacement:str; case_sensitive:bool=True
    episode_ids:list[int]|None=None # None = every episode in the project

class TextReplaceEpisodeResult(BaseModel):
    episode_id:int; number:int; title:str; replaced_count:int

class TextReplaceResult(BaseModel):
    episodes:list[TextReplaceEpisodeResult]; total_replaced:int

class SystemSettingsUpdate(BaseModel):
    # Empty string clears the override (reverts to the env var). Omitted
    # (unset) fields are left untouched.
    qdrant_url:str|None=None
    ollama_url:str|None=None
    ollama_model:str|None=None
    ollama_embed_model:str|None=None
    controller_ollama_url:str|None=None
    controller_ollama_model:str|None=None
    translator_ollama_url:str|None=None
    translator_ollama_model:str|None=None
    translator_pool:list[dict]|None=None  # [] clears it
    # API keys: empty string clears the stored key (falls back to the env var).
    ollama_api_key:str|None=None
    controller_ollama_api_key:str|None=None
    # cors_origins is intentionally NOT a field here — CORS_ORIGINS can only
    # be set via env/.env, not from this endpoint. See
    # models.RuntimeConfig's docstring for why.
class TranslateRequest(BaseModel): language:str
class TranslateJobOut(BaseModel):
    id:int; source_project_id:int; project_id:int|None; language:str; status:str
    total_episodes:int; processed_episodes:int; last_message:str; progress_percent:float=0.0
class TranslateAllJobOut(BaseModel):
    id:int; source_project_id:int; status:str; total_languages:int; done_languages:int; failed:list[str]=[]; current_language:str=''; last_message:str
class RetranslateJobOut(BaseModel):
    id:int; episode_id:int; status:str; last_message:str; episode:dict|None=None
class DigestRequest(BaseModel): ratio:float=0.5; name:str=''
class DigestResult(BaseModel): project:ProjectOut; source_episode_count:int; episode_count:int; source_chars:int; chars:int; source_numbers:list[int]
class CoverPromptOut(BaseModel): prompt:str
class CoverPromptRequest(BaseModel): style:str=''; custom_style:str=''
class CoverStateIn(BaseModel): prompt:str|None=None; style:str|None=None; custom_style:str|None=None; provider:str|None=None; overlay:bool|None=None
class CoverStateOut(BaseModel): prompt:str; style:str; custom_style:str; provider:str; overlay:bool=True
class CoverStyleOut(BaseModel): key:str; label:str
class CoverStylesOut(BaseModel): default:str; styles:list[CoverStyleOut]
class CoverGenerateRequest(BaseModel): provider:str; prompt:str; style:str=''; custom_style:str=''; overlay:bool=True
class CoverBatchRequest(BaseModel): provider:str; overlay:bool=True
class CoverBatchOut(BaseModel): id:int; project_id:int; provider:str; status:str; total:int; done:int; failed:int; current:str=''; last_message:str
class CoverJobOut(BaseModel): id:int; project_id:int; provider:str; prompt:str; status:str; filename:str|None=None; last_message:str; style:str=''; custom_style:str=''
class CoverImageOut(BaseModel): filename:str; provider:str; selected:bool; style:str=''; prompt:str=''
class CoverSelectRequest(BaseModel): filename:str
