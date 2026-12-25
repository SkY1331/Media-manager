import React from "react";

export const API=import.meta.env.VITE_API_BASE||"/api";
const POSTER=(path?:string|null,w=185)=>path?`https://image.tmdb.org/t/p/w${w}${path}`:"";

let onUnauthorized:()=>void=()=>{};
export function setOnUnauthorized(fn:()=>void){onUnauthorized=fn}

export async function apiFetch(path:string, init:RequestInit={}){
  const headers=new Headers(init.headers||{});
  if(init.body && !headers.has("Content-Type")) headers.set("Content-Type","application/json");
  const r=await fetch(`${API}${path}`,{...init,credentials:"include",headers});
  if(r.status===401) onUnauthorized();
  return r;
}

export function size(n:number){const u=["B","Ko","Mo","Go","To"];let v=n||0,i=0;while(v>=1024&&i<u.length-1){v/=1024;i++}return `${v.toFixed(i>=3?2:0)} ${u[i]}`}
export function rate(n:number){return `${size(n||0)}/s`}
export function eta(s?:number|null){
  if(s==null||s<0)return "ETA indisponible";
  if(s<60)return `${Math.round(s)} s`;
  if(s<3600)return `${Math.floor(s/60)} min`;
  const h=Math.floor(s/3600),m=Math.floor((s%3600)/60);
  return m?`${h} h ${m} min`:`${h} h`;
}
export function fmtDate(s?:string|null){
  if(!s)return "";
  const d=new Date(s+"T00:00:00");
  if(Number.isNaN(d.getTime()))return s;
  return d.toLocaleDateString("fr-FR",{day:"numeric",month:"short",year:"numeric"});
}
export function Poster({path,w=185,className="poster"}:{path?:string|null;w?:number;className?:string}){
  return path?<img className={className} src={POSTER(path,w)} alt="" loading="lazy"/>:<div className={`${className} empty`} aria-hidden/>;
}
export const POP_PERIODS:[number,string][]=[[1,"24 h"],[7,"7 j"],[30,"30 j"]];
export function popPeriodLabel(days?:number){
  return POP_PERIODS.find(([d])=>d===Number(days))?.[1]||"7 j";
}
export function fmtGrabs(n:number){
  const v=Math.round(Number(n)||0);
  if(v>=10000) return `${Math.round(v/1000)}k`;
  if(v>=1000) return `${(v/1000).toFixed(1).replace(".",",")}k`;
  return v.toLocaleString("fr-FR");
}
