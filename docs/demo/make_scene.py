"""Synthetic, copyright-free test scene for Filmfake demo images (a lit room with a window, lamp and objects)."""
import numpy as np, cv2
W,H=1728,972
rng=np.random.default_rng(3)
img=np.zeros((H,W,3),np.float32)           # RGB 0..1, display-referred
yy,xx=np.mgrid[0:H,0:W].astype(np.float32)
# wall: warm gradient with soft light falloff from the window
wall=np.stack([0.58-0.18*xx/W,0.45-0.16*xx/W,0.34-0.14*xx/W],-1)
wall*= (1.0-0.35*(yy/H))[...,None]
img[:]=wall
# subtle plaster texture (large scale only; the grain must come from Filmfake)
tex=cv2.GaussianBlur(rng.standard_normal((H,W)).astype(np.float32),(0,0),18)*0.9
img+=tex[...,None]*0.035
# floor / table plane
img[690:]=np.array([0.20,0.13,0.09])*(0.8+0.4*(yy[690:]-690)/282)[...,None]
img[686:692]=np.array([0.32,0.22,0.15])
# window: bright sky, clipped, with a mullion cross and frame
x0,y0,x1,y1=980,90,1560,560
sky=np.stack([0.78+0.2*(yy[y0:y1,x0:x1]-y0)/(y1-y0)*0+0.0,0.88*np.ones((y1-y0,x1-x0)),np.ones((y1-y0,x1-x0))],-1)
sky[...,0]=0.97; sky[...,1]=0.99; sky[...,2]=1.0
img[y0:y1,x0:x1]=sky
cv2.rectangle(img,(x0-14,y0-14),(x1+14,y1+14),(0.10,0.08,0.07),22)
cv2.line(img,((x0+x1)//2,y0),((x0+x1)//2,y1),(0.10,0.08,0.07),16)
cv2.line(img,(x0,(y0+y1)//2),(x1,(y0+y1)//2),(0.10,0.08,0.07),16)
# distant tree line seen through the glass (dark, soft)
for i in range(60):
    cx=x0+int(rng.uniform(0,x1-x0)); cy=int(y1-rng.uniform(10,60)); r=int(rng.uniform(25,55))
    cv2.circle(img,(cx,cy),r,(0.10,0.22,0.12),-1)
# lamp on the left: bright bulb + shade
cv2.rectangle(img,(240,420),(258,690),(0.12,0.09,0.07),-1)
cv2.ellipse(img,(249,300),(120,100),0,180,360,(0.85,0.62,0.30),-1)
pts=np.array([[130,300],[368,300],[330,420],[168,420]],np.int32); cv2.fillPoly(img,[pts],(0.78,0.52,0.24))
cv2.circle(img,(249,396),34,(1.0,0.98,0.90),-1)       # the bulb: clipped white
# picture frame with text, mid-left
cv2.rectangle(img,(470,150),(800,420),(0.12,0.08,0.06),-1); cv2.rectangle(img,(488,168),(782,402),(0.88,0.84,0.74),-1)
for word,pos,col in (("FILM",(520,262),(0.10,0.10,0.12)),("FAKE",(520,356),(0.62,0.10,0.08))):
    m8=np.zeros((H,W),np.uint8); cv2.putText(m8,word,pos,cv2.FONT_HERSHEY_DUPLEX,2.0,255,5,cv2.LINE_AA)
    mm=(m8.astype(np.float32)/255)[...,None]; img=img*(1-mm)+np.array(col,np.float32)*mm
# objects on the table: colour checker-ish blocks + a skin-tone sphere
cols=[(0.75,0.15,0.12),(0.15,0.55,0.20),(0.15,0.30,0.75),(0.90,0.75,0.15),(0.80,0.80,0.80),(0.15,0.15,0.15)]
for i,c in enumerate(cols):
    x=520+i*92; cv2.rectangle(img,(x,610),(x+78,690),c,-1)
sph=np.zeros((H,W),np.float32); cv2.circle(sph,(1010,640),88,1.0,-1)
shade=np.clip(1.15-np.sqrt(((xx-985)**2+(yy-605)**2))/190,0.25,1.0)
skin=np.stack([0.85*shade,0.60*shade,0.48*shade],-1)
m=cv2.GaussianBlur(sph,(0,0),1.2)[...,None]; img=img*(1-m)+skin*m
# bright specular glint on a metal object
cv2.circle(img,(1250,640),52,(0.55,0.56,0.58),-1); cv2.circle(img,(1232,622),9,(1,1,1),-1)
# lens softness + gentle vignette
img=cv2.GaussianBlur(img,(0,0),1.0)
img*= (1-0.25*(((xx-W/2)/(W/2))**2+((yy-H/2)/(H/2))**2))[...,None]
out=(np.clip(img,0,1)**1.0*255).astype(np.uint8)
cv2.imwrite("scene.png",out[...,::-1])
print(out.shape)
