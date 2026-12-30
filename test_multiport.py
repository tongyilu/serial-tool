"""Run with python3 test_multiport.py. No serial hardware needed."""
import os,sys,tempfile,threading,queue,time,subprocess,json
from unittest.mock import patch
sys.path.insert(0,os.path.dirname(os.path.abspath(__file__)))
import serial_ai as ai
from serial_share import SerialShare
from cat1_trace import DVR,CAT
class Fake:
    def __init__(self,name,ro):
        self.port=name
        self.profile=CAT if ro else DVR
        self.baudrate=2000000 if ro else 115200
        self.rx_only=ro
        self.writes=[]
    def write(self,data):
        self.writes.append(data)
        return len(data)

def setup(name,ro=False):
    s=SerialShare(Fake(name,ro), threading.Lock(),queue.Queue())
    with patch('serial_share.subprocess.Popen', side_effect=OSError('isolated test')):
        s.start_local()
    s.allow_write(True)
    return s

def rejected(**kw):
    try:ai.request(**kw)
    except OSError:return
    raise AssertionError('unexpected success')
with tempfile.TemporaryDirectory() as temp,patch.object(ai,'socket_path',return_value=os.path.join(temp,'test.sock')):
    a=setup('COM3')
    b=None
    try:
        assert ai.request(op='status')['port']=='COM3'
        b=setup('COM8',True)
        assert len(ai.active_ports())==2
        try:setup('com3')
        except OSError:pass
        else:raise AssertionError('duplicate accepted')
        rejected(op='status')
        rejected(op='send',session=a.session,data='41')
        a.receive(b'abc')
        b.receive(b'xyz')
        for name,value in (('com3','616263'),('COM8','78797a')):
            assert ai.request(port=name,op='read',tail=9)['data']==value
        rejected(port='COM8',op='send',session=b.session,data='41')
        rejected(port='COM3',op='send',session=b.session,data='41')
        rejected(port='COM4',op='read',tail=2)
        rejected(port='COM3',op='send',data='41')
        ai.request(port='COM3',op='send',session=a.session,data='42')
        assert a.port.writes==[b'B'] and b.port.writes==[]
        old=a.session
        a.close()
        assert ai.request(op='status')['port']=='COM8'
        a=setup('COM3')
        rejected(port='COM3',op='send',session=old,data='41')
        assert not a.port.writes
        assert ai.request(port='COM8',op='read',tail=9)['data']=='78797a'
    finally:
        a.close()
        if b:b.close()
    assert not ai.active_ports()
print('multi-port isolation, same-port lock, hot close, reconnect, stale session and CAT1 read-only: PASS')
