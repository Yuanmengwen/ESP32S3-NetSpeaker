#pragma once
#include <Arduino.h>

// 配网登录页（仿小智简洁蓝白风格），由 portal 的 WebServer 直接返回
static const char PORTAL_HTML[] PROGMEM = R"rawliteral(<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NetSpeaker 配网</title>
<style>
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:linear-gradient(160deg,#eef5ff,#dbe9ff);min-height:100vh;display:flex;justify-content:center;align-items:flex-start;padding:24px 14px}
.card{width:100%;max-width:420px;background:#fff;border-radius:18px;box-shadow:0 12px 40px rgba(30,90,200,.18);padding:22px 20px 18px}
h1{margin:0 0 4px;font-size:22px;color:#1b4fd8;display:flex;align-items:center;gap:8px}
h1 small{font-size:13px;color:#93a1b8;font-weight:400}
.sub{color:#7a8aa0;font-size:13px;margin-bottom:14px}
label{display:block;font-size:13px;color:#44506a;margin:14px 0 6px;font-weight:600}
.ulist{max-height:228px;overflow:auto;border:1px solid #e3eaf5;border-radius:12px;background:#f9fbff}
.item{display:flex;justify-content:space-between;align-items:center;padding:11px 12px;border-bottom:1px solid #eef2f9;cursor:pointer;font-size:15px;color:#22304a}
.item:last-child{border-bottom:0}
.item.on{background:#e8f0ff;color:#1b4fd8;font-weight:600}
.item .r{font-size:12px;color:#93a1b8;white-space:nowrap}
.item.on .r{color:#1b4fd8}
.tip{padding:16px 12px;font-size:13px;color:#8b98ad}
.pw{position:relative}
input[type=text],input[type=password]{width:100%;height:44px;border:1px solid #d4deee;border-radius:12px;padding:0 46px 0 12px;font-size:15px;outline:none;color:#22304a;background:#fbfdff}
input:focus{border-color:#3b82f6;box-shadow:0 0 0 3px rgba(59,130,246,.15)}
.eye{position:absolute;right:4px;top:6px;width:36px;height:32px;border:0;background:none;color:#8b98ad;font-size:13px;cursor:pointer}
.go{margin-top:18px;width:100%;height:46px;border:0;border-radius:12px;background:linear-gradient(90deg,#2563eb,#3b82f6);color:#fff;font-size:16px;font-weight:600;letter-spacing:2px;cursor:pointer}
.go:disabled{opacity:.5}
.go:active{transform:scale(.985)}
.msg{margin-top:12px;font-size:13px;line-height:1.5;min-height:20px;color:#66758c;word-break:break-all}
.msg.ok{color:#18a058}.msg.err{color:#e5484d}
.refresh{float:right;margin-top:2px;font-size:12px;color:#3b82f6;background:none;border:0;cursor:pointer}
.foot{margin-top:16px;padding-top:12px;border-top:1px dashed #e3eaf5;font-size:12px;color:#93a1b8;line-height:1.8}
</style></head><body>
<div class="card">
<h1>NetSpeaker <small>网络音响配网</small></h1>
<div class="sub">选择家里的 2.4GHz WiFi 并输入密码，设备会自动连接。</div>
<label>附近的 WiFi <button class="refresh" onclick="scan()">重新扫描</button></label>
<div class="ulist" id="list"><div class="tip">正在扫描…</div></div>
<label>WiFi 密码</label>
<div class="pw"><input id="pw" type="password" placeholder="输入 WiFi 密码（开放网络可留空）" autocomplete="off"><button class="eye" id="eye" onclick="toggle()">显示</button></div>
<button class="go" id="go" disabled onclick="connect()">连 接</button>
<div class="msg" id="msg"></div>
<div class="foot">设备热点：<b>NetSpeaker-XXXX</b>　配置地址：<b>192.168.4.1</b><br>仅支持 2.4GHz WiFi；连接成功后设备会自动重启并连网。</div>
</div>
<script>
var cur=null, nets=[];
function $(id){return document.getElementById(id)}
function esc(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;')}
function toggle(){var p=$('pw'),e=$('eye');p.type=(p.type=='password')?'text':'password';e.textContent=(p.type=='password')?'显示':'隐藏'}
function scan(n){
 n=n||0;
 $('list').innerHTML='<div class="tip">正在扫描附近的 WiFi…</div>';
 fetch('/scan').then(function(r){return r.json()}).then(function(a){
   nets=a;cur=null;$('go').disabled=true;
   if(!a.length){$('list').innerHTML='<div class="tip">没扫到 WiFi，请点右上角“重新扫描”</div>';return}
   var h='';
   for(var i=0;i<a.length;i++){
     var n2=a[i], r=n2.r, bars=r>-55?'▂▄▆█':(r>-68?'▂▄▆':'▂▄'), lock=n2.e?' \uD83D\uDD12':'';
     h+='<div class="item" onclick="pick('+i+',this)"><span>'+esc(n2.s)+lock+'</span><span class="r">'+bars+'</span></div>';
   }
   $('list').innerHTML=h;
 }).catch(function(){
   if(n<2){setTimeout(function(){scan(n+1)},1200);return}
   $('list').innerHTML='<div class="tip">扫描失败，请点“重新扫描”重试</div>';
 });
}
function pick(i,el){
 cur=nets[i];$('go').disabled=false;
 var its=document.querySelectorAll('.item');for(var k=0;k<its.length;k++)its[k].classList.remove('on');
 el.classList.add('on');$('msg').className='msg';$('msg').textContent='已选择：'+cur.s;$('pw').focus();
}
function connect(){
 if(!cur)return;
 $('go').disabled=true;$('msg').className='msg';$('msg').textContent='正在连接 '+cur.s+'，请稍候（最长约 15 秒）…';
 var body='ssid='+encodeURIComponent(cur.s)+'&pass='+encodeURIComponent($('pw').value);
 fetch('/connect',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:body})
 .then(function(r){return r.json()}).then(function(j){
   $('msg').className='msg '+(j.ok?'ok':'err');$('msg').textContent=j.msg;
   if(!j.ok)$('go').disabled=false;
 }).catch(function(){
   $('msg').className='msg err';$('msg').textContent='连接过程中热点可能短暂断开，请重新连上热点后刷新本页查看结果。';
   $('go').disabled=false;
 });
}
scan();
</script></body></html>)rawliteral";
