from PIL import Image
import numpy as np
a=np.asarray(Image.open('full_1.png').convert('RGB')).astype(int)
H,W,_=a.shape
body=(a[...,0]<20)&(a[...,1]>30)&(a[...,1]<60)&(a[...,2]>40)&(a[...,2]<75)
ys=np.where(body.sum(1)>500)[0]; xs=np.where(body.sum(0)>300)[0]
print('body y',ys[0],ys[-1],'x',xs[0],xs[-1])
# title bar light region above body
light=(a.min(2)>215)
col=W//2
y=ys[0]-1
while light[y,col]: y-=1
print('titlebar top', y+1)
# corners: print row of title bar top to find rounded start
r=y+1
lx=np.where(light[r+8])[0]; print('title row x range', lx[0], lx[-1])
