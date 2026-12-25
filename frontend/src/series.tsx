import React,{useCallback,useEffect,useRef,useState} from "react";
import{POP_PERIODS,Poster,apiFetch,fmtDate,fmtGrabs,popPeriodLabel,size}from"./common";

type Episode={number:number;title:string;air_date?:string|null;state:"owned"|"sent"|"missing"|"upcoming"};
type Season={number:number;name:string;year?:number|null;episodes:Episode[]};
type Follow={id:number;tmdb_id:number;title:string;year?:number|null;poster_path?:string|null;seasons:number[];future:boolean;auto_download:boolean;status:string;note?:string|null;have:number;wanted:number};
type Card={tmdb_id:number;title:string;year?:number|null;poster_path?:string|null;vote_average?:number;c411_grabs?:number;owned?:boolean;followed?:boolean;release_date?:string|null};
type Detail=Card&{overview?:string;vote_count?:number;ended:boolean;plex_url?:string|null;seasons:Season[];follow:Follow|null};
type Release={id:number;title:string;label:string;scope:string;size_bytes:number;seeders:number;resolution?:string;codec?:string;score:number;accepted:boolean;tmdb_match:boolean;rejection_reason?:string};
type Upcoming={tmdb_id:number;title:string;poster_path?:string|null;season:number;episode:number;episode_title:string;air_date:string};
type Scope={season?:number;episode?:number};

const STATE:{[k in Episode["state"]]:[string,string]}={owned:["ok","En stock"],sent:["downloading","Envoyé"],missing:["missing","Manquant"],upcoming:["waiting","À venir"]};
const pad=(n:number)=>String(n).padStart(2,"0");
const code=(s:number,e:number)=>`S${pad(s)}E${pad(e)}`;
const message=(e:unknown)=>e instanceof Error&&e.message?e.message:"Erreur inattendue";

async function api(path:string,init?:RequestInit){
  const r=await apiFetch(`/series${path}`,init);
  const d=await r.json().catch(()=>({}));
  if(!r.ok)throw new Error(typeof d.detail==="string"?d.detail:"Le serveur n'a pas pu répondre");
  return d;
}

function Board({area,title,count,tools,subtitle,children}:{area:string;title:string;count:number;tools?:React.ReactNode;subtitle?:string;children:React.ReactNode}){
  return <section className={`board ${area}`}>
    <div className="board-head">
      <div className="board-title"><h2>{title} <span className="count">{count}</span></h2>{subtitle&&<p className="board-sub">{subtitle}</p>}</div>
      {tools}
    </div>
    {children}
  </section>;
}

function followBadge(f:Follow){
  if(f.status==="PAUSED")return <span className="badge paused">En pause</span>;
  if(f.wanted>0&&f.have>=f.wanted)return <span className="badge ok">À jour</span>;
  if(f.status==="FOUND")return <span className="badge found">Trouvé</span>;
  return <span className="badge waiting">En attente</span>;
}

export function SeriesView({search,onClearSearch,forceTitleMismatch,downloadsBoard,onDownload}:{
  search:{q:string;n:number};onClearSearch:()=>void;forceTitleMismatch:boolean;downloadsBoard:React.ReactNode;onDownload:()=>void;
}){
  const[results,setResults]=useState<Card[]>([]),[searching,setSearching]=useState(false),[searchMsg,setSearchMsg]=useState("");
  const[days,setDays]=useState(()=>Number(localStorage.getItem("series-days"))||7);
  const[popular,setPopular]=useState<Card[]>([]),[fresh,setFresh]=useState<Card[]>([]);
  const[discBusy,setDiscBusy]=useState(false),[discMsg,setDiscMsg]=useState("");
  const[next,setNext]=useState<Upcoming[]>([]),[follows,setFollows]=useState<Follow[]>([]);
  const[openId,setOpenId]=useState<number|null>(null);
  const discRun=useRef(0);

  const loadFollows=useCallback(async()=>{
    try{setFollows((await api("/follows")).items)}catch{}
  },[]);
  const loadCalendar=useCallback(async()=>{
    try{setNext((await api("/calendar")).items)}catch{}
  },[]);
  const loadDiscovery=useCallback(async(period:number,refresh=false)=>{
    const run=++discRun.current;
    setDiscBusy(true);setDiscMsg("");
    try{
      const d=await api(`/discovery?days=${period}${refresh?"&refresh=1":""}`);
      if(run!==discRun.current)return;
      setPopular(d.populaires);setFresh(d.nouvelles);setDiscMsg(d.error||"");
    }catch(e){if(run===discRun.current)setDiscMsg(message(e))}
    finally{if(run===discRun.current)setDiscBusy(false)}
  },[]);

  useEffect(()=>{loadFollows();loadCalendar();const t=setInterval(loadFollows,10000);return()=>clearInterval(t)},[loadFollows,loadCalendar]);
  useEffect(()=>{loadDiscovery(days)},[days,loadDiscovery]);
  useEffect(()=>{
    let stale=false;
    setResults([]);setSearchMsg("");setSearching(!!search.q);
    if(search.q){
      setOpenId(null);
      api(`/search?q=${encodeURIComponent(search.q)}`)
        .then(d=>{if(!stale){setResults(d.results);setSearchMsg(d.message||"")}})
        .catch(e=>{if(!stale)setSearchMsg(message(e))})
        .finally(()=>{if(!stale)setSearching(false)});
    }
    return()=>{stale=true};
  },[search]);
  useEffect(()=>{
    if(openId!==null||!search.q)return;
    const onKey=(e:KeyboardEvent)=>{if(e.key==="Escape")onClearSearch()};
    window.addEventListener("keydown",onKey);
    return()=>window.removeEventListener("keydown",onKey);
  },[openId,search,onClearSearch]);

  function changed(){loadFollows();loadCalendar()}
  async function hide(id:number){
    try{
      await api(`/${id}/ignore`,{method:"POST"});
      setPopular(l=>l.filter(x=>x.tmdb_id!==id));setFresh(l=>l.filter(x=>x.tmdb_id!==id));
    }catch(e){setDiscMsg(message(e))}
  }
  const followed=new Set(follows.map(f=>f.tmdb_id));

  function tile(x:Card){
    return <div className="card tile" key={x.tmdb_id} onClick={()=>setOpenId(x.tmdb_id)} title={x.title}>
      <Poster path={x.poster_path} w={342} className="poster tile-poster"/>
      {!x.poster_path&&<span className="result-fallback" aria-hidden>{x.title[0]}</span>}
      {x.owned&&<span className="badge ok result-badge">En stock</span>}
      <span className="tile-notes">
        {!!x.vote_average&&<b title="Note TMDB">TMDB {x.vote_average.toFixed(1)}</b>}
        {!!x.c411_grabs&&<span title="Complétés sur C411">{fmtGrabs(x.c411_grabs)}</span>}
        {!x.c411_grabs&&x.release_date&&<span>{fmtDate(x.release_date)}</span>}
      </span>
      <button className="ghost tile-hide" onClick={e=>{e.stopPropagation();hide(x.tmdb_id)}}>Masquer</button>
    </div>;
  }
  function rail(items:Card[],empty:string){
    const shown=items.filter(x=>!followed.has(x.tmdb_id));
    return shown.length?<div className="h-scroll">{shown.map(tile)}</div>:<p className="empty-state">{discBusy?"Chargement…":empty}</p>;
  }
  const count=(items:Card[])=>items.filter(x=>!followed.has(x.tmdb_id)).length;

  return <>
    <div className="workspace">
      <div className="col-main">
        {search.q?<Board area="board-results" title="Résultats" count={results.length} subtitle={`pour « ${search.q} »`} tools={<button className="ghost" onClick={onClearSearch}>Retour</button>}>
          {results.length===0?<p className="empty-state">{searching?"Recherche en cours…":searchMsg}</p>:
          <div className="results-grid">{results.map(x=><button className="result-card" key={x.tmdb_id} onClick={()=>setOpenId(x.tmdb_id)} title={x.title}>
            <span className="result-poster">
              <Poster path={x.poster_path} w={342} className="poster tile-poster"/>
              {!x.poster_path&&<span className="result-fallback" aria-hidden>{x.title[0]}</span>}
              {followed.has(x.tmdb_id)?<span className="badge waiting result-badge">Suivie</span>:x.owned?<span className="badge ok result-badge">En stock</span>:null}
            </span>
            <span className="result-meta"><b>{x.title}</b><small>{x.year||"—"}</small></span>
          </button>)}</div>}
        </Board>:<>
          <Board area="board-nouv" title="Populaires sur C411" count={count(popular)} subtitle={`Les plus complétées · ${popPeriodLabel(days)}`} tools={<div className="board-tools">
            <div className="period-switch" role="group" aria-label="Période de popularité">
              {POP_PERIODS.map(([d,label])=><button key={d} className={`ghost ${d===days?"on":""}`} disabled={discBusy} onClick={()=>{localStorage.setItem("series-days",String(d));setDays(d)}}>{label}</button>)}
            </div>
            <button className="ghost" onClick={()=>loadDiscovery(days,true)} disabled={discBusy}>{discBusy?"Chargement…":"Actualiser"}</button>
          </div>}>
            {discMsg&&<p className="empty-msg">{discMsg}</p>}
            {rail(popular,"Aucune série populaire sur cette période.")}
          </Board>
          <Board area="board-attend" title="Nouvelles séries" count={count(fresh)}>{rail(fresh,"Aucune nouvelle série dans la fenêtre choisie.")}</Board>
          <Board area="board-class" title="Prochains épisodes" count={next.length}>
            {next.length===0?<p className="empty-state">{follows.length?"Aucun épisode annoncé pour les séries suivies.":"Suivez une série pour voir ses prochains épisodes."}</p>:
            <div className="h-scroll">{next.map(x=><div className="card next-card" key={`${x.tmdb_id}-${x.season}-${x.episode}`} onClick={()=>setOpenId(x.tmdb_id)}>
              <Poster path={x.poster_path}/>
              <span className="meta"><b>{x.title}</b><small>{code(x.season,x.episode)}{x.episode_title?` · ${x.episode_title}`:""}</small><small>{fmtDate(x.air_date)}</small></span>
            </div>)}</div>}
          </Board>
        </>}
      </div>
      <div className="col-side">
        <Board area="board-wish" title="Séries suivies" count={follows.length}>
          {follows.length===0?<p className="empty-state">Aucune série suivie. Recherchez une série pour en ajouter une.</p>:
          <div className="side-list">{follows.map(f=><div className="card list-item wish-item" key={f.id} onClick={()=>setOpenId(f.tmdb_id)}>
            <div className="list-item-head">
              <Poster path={f.poster_path}/>
              <span className="meta">
                <b>{f.title}</b>
                <small>{f.wanted?`${f.have}/${f.wanted} épisodes`:"En attente de diffusion"}</small>
                <span className="meta-row">{followBadge(f)}{f.auto_download&&<span className="badge auto">Auto</span>}</span>
                {f.note&&<em>{f.note}</em>}
              </span>
            </div>
            {f.wanted>0&&<div className="bar"><i style={{width:`${Math.min(100,100*f.have/f.wanted)}%`}}/></div>}
          </div>)}</div>}
        </Board>
        {downloadsBoard}
      </div>
    </div>
    {openId!==null&&<SeriesSheet key={openId} id={openId} live={follows.find(f=>f.tmdb_id===openId)} forceTitleMismatch={forceTitleMismatch} onClose={()=>setOpenId(null)} onChanged={changed} onDownload={onDownload}/>}
  </>;
}

function SeriesSheet({id,live,forceTitleMismatch,onClose,onChanged,onDownload}:{id:number;live?:Follow;forceTitleMismatch:boolean;onClose:()=>void;onChanged:()=>void;onDownload:()=>void}){
  const[series,setSeries]=useState<Detail|null>(null),[error,setError]=useState("");
  const[expanded,setExpanded]=useState<number|null>(null);
  const[seasons,setSeasons]=useState<number[]>([]),[future,setFuture]=useState(true),[auto,setAuto]=useState(false),[paused,setPaused]=useState(false);
  const[saving,setSaving]=useState(false),[followMsg,setFollowMsg]=useState("");
  const[scope,setScope]=useState<Scope|null>(null),[releases,setReleases]=useState<Release[]>([]),[searching,setSearching]=useState(false),[relMsg,setRelMsg]=useState("");
  const[dl,setDl]=useState<{[id:number]:{status:"loading"|"ok"|"error";msg?:string}}>({});
  const run=useRef(0),alive=useRef(true);

  const load=useCallback(async()=>{
    const d:Detail=await api(`/${id}`);
    if(alive.current)setSeries(d);
    return d;
  },[id]);
  function resetForm(f:Follow|null){
    setSeasons(f?.seasons||[]);setFuture(f?f.future:true);setAuto(!!f?.auto_download);setPaused(f?.status==="PAUSED");
  }
  useEffect(()=>{
    alive.current=true;
    load().then(d=>{if(alive.current)resetForm(d.follow)}).catch(e=>{if(alive.current)setError(message(e))});
    return()=>{alive.current=false};
  },[load]);
  // Le suivi auto tourne en arrière-plan : rafraîchir les épisodes quand il avance.
  useEffect(()=>{if(live)load().catch(()=>{})},[live?.have,load]);
  useEffect(()=>{
    const onKey=(e:KeyboardEvent)=>{if(e.key==="Escape")onClose()};
    window.addEventListener("keydown",onKey);
    const prev=document.body.style.overflow;
    document.body.style.overflow="hidden";
    return()=>{window.removeEventListener("keydown",onKey);document.body.style.overflow=prev};
  },[]);

  async function find(s:Scope){
    const n=++run.current;
    setScope(s);setReleases([]);setRelMsg("");setSearching(true);setDl({});
    const p=new URLSearchParams();
    if(s.season!==undefined)p.set("season",String(s.season));
    if(s.episode!==undefined)p.set("episode",String(s.episode));
    try{
      const d=await api(`/${id}/releases?${p}`);
      if(n===run.current){setReleases(d.results);setRelMsg(d.message||"")}
    }catch(e){if(n===run.current)setRelMsg(message(e))}
    finally{if(n===run.current)setSearching(false)}
  }
  async function download(r:Release,force=false){
    if(force&&!confirm(`Cette release ne respecte pas vos paramètres (${r.rejection_reason}). Forcer le téléchargement ?`))return;
    setDl(x=>({...x,[r.id]:{status:"loading"}}));
    try{
      await api(`/releases/${r.id}/download${force?"?force=true":""}`,{method:"POST"});
      setDl(x=>({...x,[r.id]:{status:"ok"}}));
      onDownload();onChanged();
      load().catch(()=>{});
    }catch(e){setDl(x=>({...x,[r.id]:{status:"error",msg:message(e)}}))}
  }
  async function saveFollow(remove=false){
    if(remove&&!confirm("Ne plus suivre cette série ?"))return;
    setSaving(true);setFollowMsg("");
    try{
      if(remove)await api(`/${id}/follow`,{method:"DELETE"});
      else await api(`/${id}/follow`,{method:"PUT",body:JSON.stringify({seasons,future,auto_download:auto,paused})});
      const d=await load();
      resetForm(d.follow);
      setFollowMsg(remove?"Suivi arrêté.":"Suivi enregistré.");
      onChanged();
    }catch(e){setFollowMsg(message(e))}
    finally{setSaving(false)}
  }
  const scopeName=!scope||scope.season===undefined?"Toute la série":scope.episode===undefined?`Saison ${scope.season}`:code(scope.season,scope.episode);

  return <div className="scrim movie-scrim" onClick={onClose}>
    <section className="panel sheet movie-sheet" role="dialog" aria-label={series?.title||"Série"} onClick={e=>e.stopPropagation()}>
      <div className="sheet-handle" aria-hidden="true"/>
      {!series?<div className="row"><p className={error?"empty-msg":"muted"}>{error||"Chargement de la série…"}</p><button className="ghost" onClick={onClose}>Fermer</button></div>:<>
        <div className="movie-head">
          <div className="movie-head-row">
            <Poster path={series.poster_path} w={342} className="poster lg"/>
            <div className="grow">
              <div className="row movie-title-row">
                <div><h2>{series.title}</h2><p className="muted">{[series.year,series.ended?"Terminée":"En cours"].filter(Boolean).join(" · ")}</p></div>
                <button className="ghost" onClick={onClose}>Fermer</button>
              </div>
              <p className="status-line">
                {!!series.vote_average&&<span className="badge auto">TMDB ★ {series.vote_average} · {series.vote_count} votes</span>}
                {series.owned&&<span className="badge ok">En stock</span>}
                {series.follow&&followBadge(live||series.follow)}
                {series.follow&&live?.note&&<span className="badge waiting">{live.note}</span>}
              </p>
              {series.overview&&<p className="muted movie-overview">{series.overview}</p>}
              <div className="actions">
                <button onClick={()=>find({})} disabled={searching}>Chercher toute la série</button>
                {series.plex_url&&<a className="plex-link" href={series.plex_url} target="_blank" rel="noopener noreferrer">Ouvrir dans Plex</a>}
              </div>
            </div>
          </div>
        </div>
        <div className="movie-body">
          {scope?<>
            <div className="sheet-head"><h3 className="release-heading">C411 · {scopeName} {!searching&&<span className="count">{releases.length}</span>}</h3>
              <button className="ghost" onClick={()=>{run.current++;setSearching(false);setScope(null)}}>Retour aux saisons</button></div>
            {searching&&<p className="busy"><span className="spinner" aria-hidden="true"/><span>Recherche C411…</span></p>}
            {!searching&&relMsg&&<div className="c411-fallback"><p>{relMsg}</p></div>}
            <div className="release-list">{releases.map(r=>{
              const d=dl[r.id];
              return <div className={`release ${r.accepted?"accepted":"rejected"}`} key={r.id}>
                <div className="release-info">
                  <span className="badge auto">{r.label}</span>
                  <b>{r.title}</b>
                  <small>{[size(r.size_bytes),`S:${r.seeders}`,r.resolution,r.codec,`score ${r.score}`].filter(Boolean).join(" · ")}</small>
                  {!r.accepted&&<em>{r.rejection_reason}</em>}
                  {d?.status==="error"&&<em>{d.msg}</em>}
                </div>
                <div className="release-action">
                  {d?.status==="ok"?<p className="dl-ok"><span className="check-ok" aria-hidden="true"/>Ajouté</p>
                  :d?.status==="loading"?<button disabled className="btn-busy"><span className="spinner" aria-hidden="true"/>Ajout…</button>
                  :r.accepted?<button onClick={()=>download(r)}>Télécharger</button>
                  :r.tmdb_match||forceTitleMismatch?<button className="ghost" onClick={()=>download(r,true)}>Forcer</button>:null}
                </div>
              </div>;
            })}</div>
          </>:<>
            <div className="follow-box">
              <label><input type="checkbox" checked={future} onChange={e=>setFuture(e.target.checked)}/>Futurs épisodes</label>
              <label><input type="checkbox" checked={auto} onChange={e=>setAuto(e.target.checked)}/>Téléchargement auto</label>
              {series.follow&&<label><input type="checkbox" checked={paused} onChange={e=>setPaused(e.target.checked)}/>En pause</label>}
              <div className="actions">
                {followMsg&&<span className="muted" role="status">{followMsg}</span>}
                {series.follow&&<button className="ghost danger" onClick={()=>saveFollow(true)} disabled={saving}>Ne plus suivre</button>}
                <button onClick={()=>saveFollow()} disabled={saving||(!future&&!seasons.length)}>{saving?"Enregistrement…":series.follow?"Enregistrer":"Suivre la série"}</button>
              </div>
            </div>
            {series.seasons.map(s=>{
              const have=s.episodes.filter(e=>e.state==="owned").length;
              const open=expanded===s.number;
              return <div className="season" key={s.number}>
                <div className="season-head">
                  <label title="Suivre cette saison"><input type="checkbox" aria-label={`Suivre ${s.name}`} checked={seasons.includes(s.number)} onChange={e=>setSeasons(l=>e.target.checked?[...l,s.number]:l.filter(n=>n!==s.number))}/>Suivre</label>
                  <button className="season-toggle" aria-expanded={open} onClick={()=>setExpanded(open?null:s.number)}>{open?"▾":"▸"} {s.name}<small>{[s.year,`${have}/${s.episodes.length} en stock`].filter(Boolean).join(" · ")}</small></button>
                  <button className="ghost" onClick={()=>find({season:s.number})}>Chercher la saison</button>
                </div>
                {open&&s.episodes.map(e=><div className="episode" key={e.number}>
                  <span className="episode-number">E{pad(e.number)}</span>
                  <span>{e.title}{e.air_date&&<small>{fmtDate(e.air_date)}</small>}</span>
                  <span className={`badge ${STATE[e.state][0]}`}>{STATE[e.state][1]}</span>
                  {(e.state==="missing"||e.state==="sent")&&<button className="ghost" onClick={()=>find({season:s.number,episode:e.number})}>Chercher</button>}
                </div>)}
              </div>;
            })}
          </>}
        </div>
      </>}
    </section>
  </div>;
}
