import subprocess, numpy as np, sys
W,H=1920,1080; GX,GY,GW,GH=523,93,1397,893
def stream(cmd,w,h):
    p=subprocess.Popen(cmd,stdout=subprocess.PIPE); s=w*h*3
    while True:
        b=p.stdout.read(s)
        if len(b)<s: break
        yield np.frombuffer(b,np.uint8).reshape(h,w,3)
fin=stream(["ffmpeg","-loglevel","error","-i",sys.argv[1],"-f","rawvideo","-pix_fmt","rgb24","-"],W,H)
gif=stream(["ffmpeg","-loglevel","error","-i","demo.gif","-vf",f"fps=24,trim=0:10,setpts=PTS-STARTPTS,scale={GW}:{GH}:flags=lanczos","-f","rawvideo","-pix_fmt","rgb24","-"],GW,GH)
mask=np.load("window_mask.npy")>0.999
m=mask[GY:GY+GH,GX:GX+GW]
res=[]
for i,(f,g) in enumerate(zip(fin,gif)):
    d=np.abs(f[GY:GY+GH,GX:GX+GW].astype(int)-g.astype(int)).max(2)[m]
    res.append((d.mean(), np.percentile(d,99.9), (d>48).mean()*100))
r=np.array(res)
print(sys.argv[1],"frames",len(r),"mean %.2f  p99.9 max %.1f  %%>48 max %.4f"%(r[:,0].mean(),r[:,1].max(),r[:,2].max()))
