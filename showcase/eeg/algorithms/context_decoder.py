"""Causal batch decoder. Arrays have axes trial, observed prefix, class/feature."""
from prepare import fi, np

BASE = {'FAST':dict(kind='original',start=200,margin=.03),
        'ROBUST':dict(kind='original',threshold=.65)}
HIST = {'FAST':(.9615,297.339),'ROBUST':(.98,289.683)}

def candidates(arm):
    original = BASE[arm]
    if arm=='FAST':
        sweep=[dict(kind='threshold',start=t,margin=m) for t in (200,240,280) for m in (.03,.06,.10)
               if (t,m)!=(200,.03)]
    else:
        sweep=[dict(kind='threshold',threshold=p) for p in (.55,.75,.85)]
    return [original]+sweep+[dict(kind='calibrated',threshold=p) for p in (.80,.90,.95)]

def margin(scores):
    sorted_scores=np.sort(scores,axis=-1)
    return (sorted_scores[...,-1]-sorted_scores[...,-2])/np.maximum(abs(sorted_scores[...,-1]),1e-12)

def features(arrays,arm):
    if arm=='FAST':
        scores=arrays['fast']
        times=np.asarray(fi.GRID_A[:scores.shape[1]])
        valid=arrays['fast_valid'].astype(bool)
        normalized=scores/np.maximum(scores.sum(-1,keepdims=True),1e-12)
        prefix=np.cumsum(normalized,axis=1)/np.arange(1,1+scores.shape[1])[None,:,None]
        extra=dict(meanTop=prefix.argmax(-1),meanMargin=margin(prefix))
    else:
        scores=arrays['notch']
        times=np.asarray(fi.GRID_B[:scores.shape[1]])
        valid=arrays['gate'].astype(bool) & np.isfinite(arrays['quality']).all(-1) & (margin(scores)>0)
        probs=fi.B.probabilities({k:arrays[k] for k in ('base','notch','quality','squared')},fi.MODEL_B)
        extra=dict(dynamic=probs['dynamic'],old=probs['old_notch'],long=probs['long_notch'])
    top=scores.argmax(-1)
    m=margin(scores)
    same=np.zeros_like(valid)
    same[:,1:]=valid[:,1:] & valid[:,:-1] & (top[:,1:]==top[:,:-1])
    age=np.zeros_like(m)
    for j in range(1,len(times)):
        age[:,j]=np.where(same[:,j],age[:,j-1]+times[j]-times[j-1],0)
    x=[np.broadcast_to(times,top.shape),m,age]
    if arm=='ROBUST':
        x.append(extra['dynamic'])
    return dict(top=top,margin=m,valid=valid,times=times,same=same,x=np.stack(x,axis=-1),**extra)

def sigmoid(z):
    return 1/(1+np.exp(-np.clip(z,-50,50)))

def fit(examples,arm):
    # Each person's total equals the mean training trial count; one unit per trial on average.
    xs,ys,weights=[],[],[]
    average_n=np.mean([len(y) for d,y in examples])
    for d,y in examples:
        mask=d['valid'] & (d['margin']>0)
        if arm=='FAST':
            mask &= np.logical_and.accumulate(d['valid'],axis=1)
        count=mask.sum(axis=1)
        usable=count>0
        assert usable.any()
        w=average_n/usable.sum()/np.maximum(count,1)
        xs.append(d['x'][mask])
        ys.append((d['top']==y[:,None])[mask])
        weights.append(np.broadcast_to(w[:,None],mask.shape)[mask])
    x,y,w=np.concatenate(xs),np.concatenate(ys),np.concatenate(weights)
    mu=np.average(x,axis=0,weights=w)
    scale=np.sqrt(np.average((x-mu)**2,axis=0,weights=w))
    scale[scale<1e-10]=1.
    x=np.column_stack((np.ones(len(y)),(x-mu)/scale))
    coef=np.zeros(x.shape[1])
    penalty=np.eye(len(coef))
    penalty[0,0]=0
    for _ in range(60):
        p=sigmoid(x@coef)
        grad=x.T@(w*(p-y))+penalty@coef
        curvature=w*p*(1-p)
        step=np.linalg.solve(x.T@(x*curvature[:,None])+penalty,grad)
        coef-=step
        if np.max(abs(step))<1e-9:
            break
    assert np.max(abs(x.T@(w*(sigmoid(x@coef)-y))+penalty@coef))<1e-6
    return dict(mean=mu.tolist(),scale=scale.tolist(),coef=coef.tolist(),C=1)

def predict(d,arm,cfg,model=None):
    t,top,v,m=d['times'],d['top'],d['valid'],d['margin']
    if arm=='FAST':
        slow_now=v & (t>=300) & (m>=.15)
        slow=d['same'] & slow_now & np.column_stack((np.zeros(len(top),bool),slow_now[:,:-1]))
        stop_invalid=~v
        if cfg['kind']!='calibrated':
            fast=(t>=cfg['start']) & (top==d['meanTop']) & (d['meanMargin']>=cfg['margin'])
    else:
        slow=(t>=300) & d['same'] & (d['long']>=.98)
        stop_invalid=np.zeros_like(v)
        if cfg['kind']!='calibrated':
            fast=(m>=.03) & np.where(t<=240,d['dynamic']>=cfg['threshold'],d['old']>=.65)
    if cfg['kind']=='calibrated':
        co=np.asarray(model['coef'])
        probability=sigmoid(co[0]+((d['x']-model['mean'])/model['scale'])@co[1:])
        fast=probability>=cfg['threshold']
        if arm=='ROBUST':
            fast &= m>=.03
    fast &= v & (m>0)
    rows=np.arange(len(top))
    output=[]
    for q in (-1,0,1,2):
        stop=slow | stop_invalid | (t==1000) | (fast & (top==q))
        j=stop.argmax(1)
        emitted=stop.any(1)
        classes=np.where(emitted & v[rows,j],top[rows,j],-1)
        ms=np.where(emitted,t[j],-1)
        output.append(np.stack((classes,ms),axis=-1))
    return np.stack(output,axis=1)
