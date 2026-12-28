import asyncio
from unittest.mock import patch
import grpc, pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry
from custom_components.nest_talk import api, camera as cam
from custom_components.nest_talk.auth import SSO_URL, is_valid_issue_token, merge_cookies
from custom_components.nest_talk.sdp import add_candidates, fix_answer, wants_to_talk
from custom_components.nest_talk.wire import Message, WireError, field as f

GID = "11111111-2222-3333-4444-555555555555"
NID = "DEVICE_0123456789ABCDEF"
ISSUE = "https://accounts.google.com/o/oauth2/iframerpc?action=issueToken&a=b%20c"
ANSWER = "v=0\r\nm=audio 9 X 111\r\na=candidate: 1 udp 1 1.2.3.4 5 typ host\r\na=candidate: 1 tcp 1 1.2.3.4 5 typ host\r\n"
def offer(d): return f"v=0\r\nt=0 0\r\nm=audio 9 X 111\r\na={d}\r\nm=video 9 X 96\r\na=recvonly\r\nm=application 9 X webrtc-datachannel\r\n"
def device(gid=GID, nid=NID, typ="DOORBELL"):
    return (f(1, f(1, gid) + f(2, f(1, "nest-home") + f(2, "x"))) + f(4, "Voordeur") + f(6, "action.devices.types." + typ)
        + f(17, f(2, "Doorbell")) + f(39, f(1, f(1, "PHX") + f(2, nid))))
GRAPH = f(2, f(1, "home") + f(6, f(1, "room") + f(5, device())) + f(7, device()) + f(7, device("light", "DEVICE_9", "LIGHT")))

class Fake(grpc.GenericRpcHandler):
    def __init__(s):
        s.calls=[]; s.graph=GRAPH; s.unauth=0; s.join=f(1,ANSWER)+f(2,"answer")+f(3,"stream1"); s.talk_fail=0; s.join_gate=None
    def service(s, d):
        name=d.method.rsplit("/",1)[1]; meta=dict(d.invocation_metadata)
        async def h(req, ctx):
            assert meta["authorization"].startswith("Bearer tok")
            m=Message(req)
            if s.unauth: s.unauth-=1; await ctx.abort(grpc.StatusCode.UNAUTHENTICATED,"x")
            s.calls.append((name,m))
            if name=="GetHomeGraph": return s.graph
            if name=="JoinStream":
                c=m.text(3)
                if c=="offer":
                    if s.join_gate: await s.join_gate.wait()
                    return s.join
                return f(5,1) if c=="extend" else f(4,1)
            if name=="SendTalkback" and s.talk_fail: s.talk_fail-=1; await ctx.abort(grpc.StatusCode.UNAVAILABLE,"x")
            return b""
        return grpc.unary_unary_rpc_method_handler(h)
    def names(s): return [(n, m.text(3) if n=="JoinStream" else m.number(3) if n=="SendTalkback" else "") for n,m in s.calls]

@pytest.fixture
async def fake(socket_enabled):
    s=grpc.aio.server(); h=Fake(); s.add_generic_rpc_handlers((h,)); port=s.add_insecure_port("127.0.0.1:0"); await s.start()
    def ch(host, creds, options): return grpc.aio.insecure_channel(f"127.0.0.1:{port}", options=options)
    with patch.object(api.grpc.aio,"secure_channel",ch), patch.object(cam,"CANDIDATE_WAIT",0.1), patch.object(cam,"TALK_RETRY_DELAY",0.01): yield h
    await s.stop(0)

DATA={"auth_method":"google_home","refresh_token":"r","sso_device_id":"d"}
@pytest.fixture
async def entry(hass, fake, aioclient_mock):
    aioclient_mock.post(SSO_URL, json={"token":"tok","expiresIn":"3600"})
    assert await async_setup_component(hass,"homeassistant",{})
    assert await async_setup_component(hass,"labs",{})
    e=MockConfigEntry(domain="nest_talk",data=DATA); e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id); await hass.async_block_till_done()
    yield e
    if e.state is ConfigEntryState.LOADED: assert await hass.config_entries.async_unload(e.entry_id)

async def until(p):
    for _ in range(200):
        if p(): return
        await asyncio.sleep(0.01)
    raise AssertionError("timeout")
EID="camera.voordeur_talk"

async def start(ws, sdp, i=1):
    await ws.send_json({"id":i,"type":"camera/webrtc/offer","entity_id":EID,"offer":sdp})
    assert (await ws.receive_json())["success"]
    ev=(await ws.receive_json())["event"]; assert ev["type"]=="session"; return ev["session_id"]

async def test_talk(hass, hass_ws_client, entry, fake):
    assert hass.states.async_entity_ids("camera")==[EID]
    ws=await hass_ws_client(hass); fake.talk_fail=1
    sid=await start(ws, offer("sendrecv"))
    await ws.send_json({"id":2,"type":"camera/webrtc/candidate","entity_id":EID,"session_id":sid,"candidate":{"candidate":"candidate:7 1 udp 1 x.local 9 typ host","sdpMLineIndex":0}})
    msgs=[await ws.receive_json(),await ws.receive_json()]
    ans=[m for m in msgs if m["type"]=="event"][0]["event"]
    assert ans["type"]=="answer" and "candidate:1 1 udp" in ans["answer"] and "candidate:2 1 tcp" in ans["answer"]
    await until(lambda: fake.names().count(("SendTalkback",1))==2)
    j=[m for n,m in fake.calls if n=="JoinStream"][0]
    assert j.text(2)==NID and "a=candidate:7" in j.text(1).split("m=video")[0]
    t=[m for n,m in fake.calls if n=="SendTalkback"][0]; assert t.message(1).text(1)==GID and t.text(2)=="stream1"
    await ws.send_json({"id":3,"type":"unsubscribe_events","subscription":1}); assert (await ws.receive_json())["success"]
    await until(lambda: ("JoinStream","end") in fake.names())
    assert fake.names()[-2:]==[("SendTalkback",2),("JoinStream","end")]

async def test_listen_only_and_extend(hass, hass_ws_client, entry, fake):
    with patch.object(cam,"EXTEND_INTERVAL",0.05):
        ws=await hass_ws_client(hass); await start(ws, offer("recvonly")); await ws.receive_json()
        await until(lambda: fake.names().count(("JoinStream","extend"))>=2)
    assert not [n for n in fake.names() if n[0]=="SendTalkback"]
    await hass.config_entries.async_unload(entry.entry_id)
    assert ("JoinStream","end") in fake.names()

async def test_leave_during_offer(hass, hass_ws_client, entry, fake):
    fake.join_gate=asyncio.Event(); ws=await hass_ws_client(hass); await start(ws, offer("sendrecv"))
    await until(lambda: ("JoinStream","offer") in fake.names())
    await ws.close(); await asyncio.sleep(0.1); fake.join_gate.set()
    await until(lambda: ("JoinStream","end") in fake.names())
    assert not [n for n in fake.names() if n[0]=="SendTalkback"]

async def test_refused_and_token_refresh(hass, hass_ws_client, entry, fake):
    ws=await hass_ws_client(hass); fake.join=f(8,11); fake.unauth=1
    await start(ws, offer("recvonly")); ev=(await ws.receive_json())["event"]
    assert ev["type"]=="error" and "privacy switch" in ev["message"]

async def test_capabilities(hass, hass_ws_client, entry):
    ws=await hass_ws_client(hass)
    from homeassistant.components import labs
    for on in (False, True):
        if on: await labs.async_update_preview_feature(hass,"camera","two_way_audio",True)
        await ws.send_json_auto_id({"type":"camera/capabilities","entity_id":EID})
        r=(await ws.receive_json())["result"]
        assert r["two_way_audio"] is on and r["frontend_stream_types"]==["web_rtc"]
    await ws.send_json_auto_id({"type":"camera/webrtc/get_client_config","entity_id":EID})
    assert (await ws.receive_json())["result"]["dataChannel"]=="webrtc-datachannel"

async def test_cookie_flow_and_rotation(hass, fake, aioclient_mock):
    aioclient_mock.get(ISSUE, json={"access_token":"tok","expires_in":3599}, headers={"Set-Cookie":"SIDCC=new; Path=/; Secure"})
    r=await hass.config_entries.flow.async_init("nest_talk",context={"source":"user"}); assert r["type"]=="menu"
    r=await hass.config_entries.flow.async_configure(r["flow_id"],{"next_step_id":"cookie"})
    r=await hass.config_entries.flow.async_configure(r["flow_id"],{"issue_token":"https://evil.example/","cookie":"SIDCC=a"}); assert r["errors"]=={"issue_token":"invalid_issue_token"}
    r=await hass.config_entries.flow.async_configure(r["flow_id"],{"issue_token":ISSUE,"cookie":"A=1; SIDCC=old"})
    assert r["type"]=="create_entry" and r["data"]["cookie"]=="A=1; SIDCC=new"
    await hass.async_block_till_done()

async def test_no_camera_and_bad_auth(hass, fake, aioclient_mock):
    aioclient_mock.post(SSO_URL, json={"token":"tok"}); fake.graph=b""
    r=await hass.config_entries.flow.async_init("nest_talk",context={"source":"user"})
    r=await hass.config_entries.flow.async_configure(r["flow_id"],{"next_step_id":"google_home"})
    r=await hass.config_entries.flow.async_configure(r["flow_id"],{"refresh_token":"r"}); assert r["errors"]=={"base":"no_cameras"}
    aioclient_mock.clear_requests(); aioclient_mock.post(SSO_URL,status=401)
    r=await hass.config_entries.flow.async_configure(r["flow_id"],{"refresh_token":"r"}); assert r["errors"]=={"base":"invalid_auth"}
    e=MockConfigEntry(domain="nest_talk",data=DATA); e.add_to_hass(hass); await hass.config_entries.async_setup(e.entry_id)
    assert e.state is ConfigEntryState.SETUP_ERROR
    assert any(x["context"]["source"]=="reauth" for x in hass.config_entries.flow.async_progress())

def test_units():
    assert is_valid_issue_token(ISSUE)
    for u in ("http://accounts.google.com/","https://accounts.google.com.evil.com/","https://accounts.google.com@evil.com/","x"): assert not is_valid_issue_token(u)
    assert merge_cookies("a=1=2; b=3",{"b":"4","c":"5"})=="a=1=2; b=4"
    assert fix_answer("a=candidate:5 1 udp\r\n")=="a=candidate:5 1 udp\r\n"
    assert not wants_to_talk(offer("recvonly")) and wants_to_talk(offer("sendrecv"))
    assert add_candidates(offer("recvonly"),[])==offer("recvonly")
    with pytest.raises(WireError): Message(b"\x0a\x05a")
