"""Public connection status derived from live, authenticated protocol sessions."""
import hashlib


def public_device_id(identity):
    return hashlib.sha256(identity.encode()).hexdigest()[:12]


def connection_status(peers, now, wall_time):
    devices = []
    authenticating = False
    for address, peer in peers.items():
        age = max(0, now - peer.last_seen)
        if age >= 90 or peer.session.physical.state != 'synced':
            continue
        if peer.session.trusted:
            identities=[getattr(getattr(control,'auth_result',None),'peer_identity',None)
                        for control in getattr(peer.session,'logical',{}).values() if control.trusted]
            identity=next((item for item in identities if item is not None),None)
            stable_identity=getattr(identity,'did',None) or repr(address)
            devices.append({
                'id': public_device_id(stable_identity),
                'name': '我的手机',
                'authenticated': True,
                'lastSeen': int(wall_time - age),
                **{key:value for key,value in getattr(peer.session,'device_metadata',{}).items()
                   if key in {'model','marketName','osVersion'}},
            })
        else:
            authenticating = True
    return {'state': 'connected' if devices else 'authenticating' if authenticating else 'waiting',
            'authenticated': bool(devices), 'devices': devices}
