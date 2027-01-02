// The 3D controller. Our own drawing, built from simple shapes.
import * as V from './vendor/three.module.min.js';
const half=[[0,120],[50,121],[100,119],[133,108],[153,82],[167,38],[177,-14],[184,-64],[182,-98],[166,-121],[146,-124],[126,-109],[108,-82],[88,-54],[64,-40],[34,-36],[0,-35]].map(p=>[p[0]/100,p[1]/100]);
const full=[...half,...half.slice(1,-1).reverse().map(p=>[-p[0],p[1]])];
const smooth=n=>new V.CatmullRomCurve3(full.map(p=>new V.Vector3(p[0],p[1],0)),true,'centripetal').getSpacedPoints(n).slice(0,-1);
const inset=(pts,d)=>pts.map((p,i)=>{const a=pts.at(i-1),b=pts[(i+1)%pts.length],t=b.clone().sub(a).normalize();return new V.Vector3(p.x+t.y*d,p.y-t.x*d,0)});
const shape=(pts)=>new V.Shape(pts.map(p=>new V.Vector2(p.x,p.y)));
const ext=(sh,depth,bev,seg=8)=>new V.ExtrudeGeometry(sh,{depth,bevelEnabled:bev>0,bevelThickness:bev,bevelSize:bev,bevelOffset:-bev,bevelSegments:seg,curveSegments:24});
const rrect=(w,h,r)=>{const s=new V.Shape(),x=-w/2,y=-h/2;s.moveTo(x+r,y);s.lineTo(x+w-r,y);s.quadraticCurveTo(x+w,y,x+w,y+r);s.lineTo(x+w,y+h-r);s.quadraticCurveTo(x+w,y+h,x+w-r,y+h);s.lineTo(x+r,y+h);s.quadraticCurveTo(x,y+h,x,y+h-r);s.lineTo(x,y+r);s.quadraticCurveTo(x,y,x+r,y);return s};
// A smooth body along a path: at each point a rounded cross-section, `out` from the edge and `back` from the front.
// The ends are rounded off over the part `tip` of the length.
const sweep=(path,at,tip=.2,around=28)=>{const v=[],f=[],n=path.length;path.forEach((p,i)=>{const a=path[Math.max(0,i-1)],b=path[Math.min(n-1,i+1)],t=b.clone().sub(a).normalize(),u=i/(n-1),e=Math.min(1,Math.min(u,1-u)/tip),k=Math.sqrt(Math.max(0,1-(1-e)**2)),s=at(u);
  for(let j=0;j<around;j++){const q=j/around*Math.PI*2,c=Math.cos(q),d=Math.sin(q),pow=2/s.square,x=Math.sign(c)*Math.abs(c)**pow,z=Math.sign(d)*Math.abs(d)**pow,o=s.out+x*s.thick*k+(s.bend??0)*((z*k-1)/2)**2,g=s.back+z*s.deep*(.35+.65*k);v.push(p.x-t.y*o,p.y+t.x*o,g);
   if(i<n-1){const r=i*around+j,w=i*around+(j+1)%around;f.push(r,r+around,w,w,r+around,w+around)}}});
 const g=new V.BufferGeometry();g.setAttribute('position',new V.Float32BufferAttribute(v,3));g.setIndex(f);g.computeVertexNormals();return g};
export function studio(r,dark){const s=new V.Scene();s.background=new V.Color(dark?0x0c0d10:0xcfd2d6);const add=(w,h,p,i,c=0xffffff)=>{const m=new V.Mesh(new V.PlaneGeometry(w,h),new V.MeshBasicMaterial({color:new V.Color(c).multiplyScalar(i),side:2}));m.position.set(...p);m.lookAt(0,0,0);s.add(m)};
 add(8,3,[0,7,5],dark?7:6);add(3,8,[-8,1,3],dark?3.5:3);add(3,8,[8,2,2],dark?2.2:2.5);add(10,2,[0,-7,4],dark?.5:1.2);add(1,6,[3,3,9],dark?1.5:2);
 const g=new V.PMREMGenerator(r);const t=g.fromScene(s,.035);g.dispose();for(const m of s.children){m.geometry.dispose();m.material.dispose()}return t}
export function pad(dark){
 const G=new V.Group(),P={},pts=smooth(260);
 const col=dark?{back:0x0d0e10,rim:0x3a3d42,face:'#3a3c40',face2:'#2b2d30',ink:'rgba(255,255,255,.32)',btn:0x16171a,cap:0x101113,ring:0x1b1c1f,metal:0x54575c,letter:'#c9ccd1',small:0x232528}:{back:0x24262a,rim:0xffffff,face:'#f3f4f5',face2:'#e2e4e7',ink:'rgba(50,54,60,.62)',btn:0xe9ebed,cap:0x8d9095,ring:0xc9ccd0,metal:0xd6d8dc,letter:'#5d6167',small:0xdcdee1};
 const M=(c,ro,me=0,o={})=>new V.MeshPhysicalMaterial({color:c,roughness:ro,metalness:me,...o});
 const mesh=(g,m,x=0,y=0,z=0,par=G)=>{const o=new V.Mesh(g,m);o.position.set(x,y,z);o.castShadow=o.receiveShadow=true;par.add(o);return o};
 /* shells */
 mesh(ext(shape(inset(pts,.05)),.32,.2,14),M(col.back,.55,0,{clearcoat:.2}),0,0,-.56);
 const rim=mesh(ext(shape(pts),.1,.13,14),M(col.rim,.12,0,{transparent:true,opacity:dark?.34:.4,clearcoat:1,clearcoatRoughness:dark?.45:.08,envMapIntensity:dark?.5:1,depthWrite:false}),0,0,-.06);rim.castShadow=false;rim.renderOrder=1;
 /* face with printed detail */
 const c=document.createElement('canvas');c.width=2048;c.height=1408;const x=c.getContext('2d'),S=512,cx=1024,cy=704;const g=x.createLinearGradient(0,0,0,1408);g.addColorStop(0,col.face);g.addColorStop(1,col.face2);x.fillStyle=g;x.fillRect(0,0,2048,1408);
 x.setTransform(S,0,0,-S,cx,cy);x.strokeStyle=x.fillStyle=col.ink;x.lineWidth=.007;const line=(...p)=>{x.beginPath();x.moveTo(p[0],p[1]);for(let i=2;i<p.length;i+=2)x.lineTo(p[i],p[i+1]);x.stroke()};
 for(const s of[-1,1]){line(s*.96,-.16,s*1.5,-.04);line(s*.96,-.16,s*1.06,-.5,s*1.4,-.72);x.save();x.translate(s*1.33,-.66);x.rotate(s*.38);x.fillStyle=dark?'#101113':'#2a2c30';x.beginPath();x.roundRect(-.16,-.04,.32,.08,.03);x.fill();x.restore()}
 x.beginPath();x.arc(.94,.67,.25,0,7);x.stroke();
 const tx=(s,X,Y,z=.05,w=600)=>{x.save();x.translate(X,Y);x.scale(1,-1);x.font=`${w} ${z}px Arial`;x.textAlign='center';x.fillText(s,0,0);x.restore()};
 tx('MOTOR',1.24,-.24);tx('MOTOR',-1.24,-.24);tx('L',-1.02,1.02,.07);tx('M3',-1.2,.27,.045);tx('M4',.93,-.2,.045);
 const T=new V.CanvasTexture(c);T.colorSpace=V.SRGBColorSpace;T.anisotropy=8;T.repeat.set(1/4,1/2.75);T.offset.set(.5,.5);
 mesh(ext(shape(inset(pts,.17)),.04,.035,5),M(0xffffff,dark?.5:.42,0,{map:T,clearcoat:dark?.25:.5,clearcoatRoughness:.35}),0,0,.04);
 /* light strip */
 const sp=inset(pts,.115).map(p=>p.setZ(.1)),curve=new V.CatmullRomCurve3(sp,true),tg=new V.TubeGeometry(curve,420,.034,10,true),cc=[],a=new V.Color(dark?0x1e4dff:0x3d8bff),b=new V.Color(dark?0x18c8ff:0x8cf0ff),pos=tg.attributes.position;for(let i=0;i<pos.count;i++){const q=a.clone().lerp(b,V.MathUtils.smoothstep(pos.getX(i),-1.5,1.3));cc.push(q.r,q.g,q.b)}tg.setAttribute('color',new V.Float32BufferAttribute(cc,3));
 P.light=mesh(tg,new V.MeshBasicMaterial({vertexColors:true,toneMapped:false}));P.light.castShadow=false;
 const halo=mesh(new V.TubeGeometry(curve,300,.075,8,true).setAttribute('color',new V.Float32BufferAttribute((()=>{const o=[],p=new V.TubeGeometry(curve,300,.075,8,true).attributes.position;for(let i=0;i<p.count;i++){const q=a.clone().lerp(b,V.MathUtils.smoothstep(p.getX(i),-1.5,1.3));o.push(q.r,q.g,q.b)}return o})(),3)),new V.MeshBasicMaterial({vertexColors:true,transparent:true,opacity:dark?.28:.22,depthWrite:false,toneMapped:false}));halo.castShadow=halo.receiveShadow=false;P.halo=halo;
 /* sticks */
 const lathe=p=>new V.LatheGeometry(p.map(q=>new V.Vector2(q[0],q[1])),72).rotateX(Math.PI/2);
 const stick=(X,Y,n)=>{const g=new V.Group();g.position.set(X,Y,.09);G.add(g);
  // The collar around it, with a thin bright edge, and the ball that turns in it.
  mesh(lathe([[.37,0],[.368,.03],[.35,.075],[.315,.112],[.285,.12],[.262,.112],[.25,.085],[.245,.03],[0,.02]]),M(col.ring,.3,dark?.3:.1,{clearcoat:.8,clearcoatRoughness:.25}),0,0,0,g);
  mesh(new V.TorusGeometry(.268,.008,10,72),M(dark?0x6a6d72:0xf7f8f9,.25,.7),0,0,.117,g);
  const t=new V.Group();g.add(t);t.position.z=.02;mesh(lathe([[.238,-.02],[.232,.04],[.205,.09],[.15,.13],[.08,.148],[0,.15]]),M(dark?0x222429:0xdfe1e4,.4),0,0,0,t);
  mesh(lathe([[.1,.13],[.088,.15],[.08,.17],[.08,.3]]),M(0xb9bcc1,.28,.9),0,0,0,t);
  // A thick rubber cap: round at the side, hollow on top, with a mark in each direction.
  mesh(lathe([[.07,.262],[.14,.262],[.178,.27],[.204,.29],[.217,.32],[.217,.348],[.206,.376],[.185,.393],[.166,.394],[.152,.385],[.14,.37],[.11,.36],[.05,.355],[0,.354]]),M(col.cap,.72,0,{sheen:dark?.35:.2,sheenRoughness:.6}),0,0,0,t);
  for(let i=0;i<4;i++){const a=i*Math.PI/2,k=mesh(new V.CapsuleGeometry(.006,.014,4,8),M(dark?0x2c2e32:0x6f7277,.7),Math.cos(a)*.175,Math.sin(a)*.175,.39,t);k.rotation.z=a+Math.PI/2;k.castShadow=false}
  P[n]=g;P[n+'Tilt']=t};
 stick(-.92,.7,'left');stick(.48,.15,'right');
 /* d-pad */
 const d=new V.Group();d.position.set(-.45,.18,.09);d.rotation.z=Math.PI/4;G.add(d);P.dpad=d;mesh(ext(rrect(.56,.56,.09),.06,.03),M(dark?0x131416:0x75787d,.4,.2),0,0,0,d);mesh(ext(rrect(.5,.5,.08),.05,.035,6),M(col.metal,.24,.85),0,0,.09,d);
 for(const q of[0,Math.PI/2]){const l=mesh(new V.BoxGeometry(.5,.012,.01),M(dark?0x2a2c30:0x9a9da2,.4,.6),0,0,.21,d);l.rotation.z=q+Math.PI/4;l.scale.x=.9}
 /* face buttons */
 const letter=(s,w=.17)=>{const c=document.createElement('canvas');c.width=c.height=128;const x=c.getContext('2d');x.font='700 92px Arial';x.textAlign='center';x.textBaseline='middle';x.fillStyle=col.letter;x.fillText(s,64,70);const t=new V.CanvasTexture(c);t.colorSpace=V.SRGBColorSpace;const L=new V.Mesh(new V.PlaneGeometry(w,w),new V.MeshBasicMaterial({map:t,transparent:true,toneMapped:false,depthWrite:false}));L.renderOrder=5;return L};
 P.buttons=new V.Group();G.add(P.buttons);P.buttons.position.set(.94,.67,.1);
 for(const[s,X,Y]of[['Y',0,.235],['B',.235,0],['A',0,-.235],['X',-.235,0]]){mesh(lathe([[.128,0],[.128,.05]]),M(dark?0x0b0c0d:0xb4b7bb,.3,.3),X,Y,0,P.buttons);mesh(lathe([[.112,0],[.112,.09],[.1,.12],[.07,.135],[0,.14]]),M(col.btn,.25,0,{clearcoat:1,clearcoatRoughness:dark?.3:.12,envMapIntensity:dark?.55:1}),X,Y,0,P.buttons);const l=letter(s);l.position.set(X,Y,.146);P.buttons.add(l)}
 for(const[s,X]of[['-',-.34],['+',.34]]){mesh(lathe([[.075,0],[.075,.05],[.06,.065],[0,.068]]),M(col.small,.3,0,{clearcoat:1}),X,.8,.1);const l=letter(s,.1);l.position.set(X,.8,.172);G.add(l)}
 const tri=(w,h)=>{const s=new V.Shape();s.moveTo(-w,h);s.lineTo(w,h);s.lineTo(0,-h);return s};mesh(ext(tri(.12,.075),.04,.018),M(col.small,.25,0,{clearcoat:1}),0,.6,.1);
 mesh(new V.CapsuleGeometry(.018,.12,6,12).rotateZ(Math.PI/2),new V.MeshBasicMaterial({color:b,toneMapped:false}),0,.8,.1);
 const m3=mesh(ext(tri(.075,.06),.05,.015),M(col.small,.3,0,{clearcoat:1}),-1.2,.4,.1);m3.rotation.z=.5;const m4b=mesh(ext(tri(.075,.06),.05,.015),M(col.small,.3,0,{clearcoat:1}),.9,-.08,.1);m4b.rotation.z=-2.6;P.m3=m3;P.m4=m4b;
 mesh(ext(rrect(.56,.13,.05),.05,.02),M(dark?0x3b3d41:0xe9eaec,.35,.5),0,-.265,.06);
 /* shoulders and port */
 // Bumpers follow the top edge around the corner. Triggers hang behind them and flare out at the end.
 P.trig=new V.Group();G.add(P.trig);const edge=(from,to)=>new V.CatmullRomCurve3(pts.filter(p=>p.y>.5&&p.x>from&&p.x<to).sort((a,b)=>a.x-b.x)).getSpacedPoints(48);
 const bumper=sweep(edge(.46,1.47),u=>({out:.015+.02*Math.sin(u*Math.PI),back:-.3,thick:.06,deep:.19,square:3.4}),.1),trigger=sweep(edge(.84,1.44),u=>({out:-.045,back:-.72,thick:.11,deep:.3,square:2.7,bend:.2}),.34);
 for(const s of[-1,1]){const g=new V.Group();g.scale.x=s;P.trig.add(g);mesh(bumper,M(dark?0x4a4d54:0xc6c9ce,.34,dark?.35:.55,{clearcoat:.7,clearcoatRoughness:.3}),0,0,0,g);mesh(trigger,M(dark?0x26282c:0xd3d6da,.34,.05,{clearcoat:.8,clearcoatRoughness:.25}),0,0,0,g)}
 mesh(ext(rrect(.34,.1,.04),.12,.02),M(0x090a0b,.4),0,1.17,-.2);
 const cab=new V.Group();P.cable=cab;G.add(cab);cab.position.set(0,1.24,-.14);mesh(ext(rrect(.26,.3,.05),.1,.03),M(dark?0x222427:0x2b2d31,.45),0,.12,-.04,cab);mesh(new V.TubeGeometry(new V.CatmullRomCurve3([[0,.25,0],[0,.6,0],[.1,1.2,-.1],[.5,2,-.3],[1.4,2.8,-.6]].map(p=>new V.Vector3(...p))),60,.045,12),M(dark?0x222427:0x2b2d31,.6),0,0,0,cab);
 const paint=(ca,cb)=>{for(const m of[P.light,P.halo]){const p=m.geometry.attributes.position,c=m.geometry.attributes.color,A=new V.Color(ca),B=new V.Color(cb);for(let i=0;i<p.count;i++){const q=A.clone().lerp(B,V.MathUtils.smoothstep(p.getX(i),-1.5,1.3));c.setXYZ(i,q.r,q.g,q.b)}c.needsUpdate=true}};
 return{G,P,paint}}
