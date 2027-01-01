"""Offline raw-prefix entry point. Input is the original eight-channel SDK epoch."""
from prepare import OUT, fi, np, read, verify_seal
from decoder import features, predict

def decide_raw(arm,samples,q_slot=None,mapping='NONE',bundle=None):
    if arm not in ('FAST','ROBUST') or (q_slot is not None and (type(q_slot) is not int or q_slot not in range(3))):
        raise ValueError('Invalid algorithm or context slot')
    if mapping not in ('NONE','CH1_TO_CH6_VIRTUAL'):
        raise ValueError('Unknown channel mapping')
    verify_seal()
    bundle=read(OUT/(arm+'.json')) if bundle is None else bundle
    if bundle['arm']!=arm: raise ValueError('Algorithm identity mismatch')
    x=np.asarray(samples,dtype=float).copy()
    if mapping=='CH1_TO_CH6_VIRTUAL': x[5]=x[0]
    if x.ndim!=2 or x.shape[0]!=8: raise ValueError('Expected 8 x samples')
    if x.shape[1]<1200: return dict(predictedClass=None,evidenceMs=None,state='WAIT')
    # Use the frozen raw adapter as a pure extractor in this offline single-threaded entry.
    captured={}
    original=fi.decide
    def capture(algorithm,evidence,*args,**kwargs):
        captured['data']=evidence
        return {}
    try:
        fi.decide=capture
        fi.decode_raw('M108_FAST' if arm=='FAST' else 'DYNAMIC65_ROBUST',x)
    finally:
        fi.decide=original
    ev=captured['data']
    if arm=='FAST':
        batch=dict(fast=np.array([[r['scores'] if r['qcValid'] else [0.,0.,0.] for r in ev]]),
                   fast_valid=np.array([[r['qcValid'] for r in ev]]))
    else:
        batch={k:np.asarray(v)[None] for k,v in ev.items()}
    pair=predict(features(batch,arm),arm,bundle['cfg'],bundle['model'])[0,0 if q_slot is None else q_slot+1]
    c,t=map(int,pair)
    return dict(predictedClass=None if c<0 else c,evidenceMs=None if t<0 else t,
                state='WAIT' if t<0 else ('NO_DECISION' if c<0 else 'DECIDED'))

if __name__=='__main__':
    import argparse,json
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('arm',choices=('FAST','ROBUST'))
    parser.add_argument('epoch')
    parser.add_argument('--q-slot',choices=(0,1,2),type=int)
    parser.add_argument('--mapping',choices=('NONE','CH1_TO_CH6_VIRTUAL'),default='NONE')
    parser.add_argument('--samples',type=int)
    args=parser.parse_args()
    with np.load(args.epoch,allow_pickle=False) as z: x=z['samples'][:,:args.samples]
    print(json.dumps(decide_raw(args.arm,x,args.q_slot,args.mapping)))
