import copy
from dataclasses import replace
import pytest
from gateway.settings import Settings,private_directory

@pytest.fixture
def settings(tmp_path):
    token=tmp_path/"upstream.json"
    token.write_text('{"token":"test-placeholder-never-a-real-token"}')
    token.chmod(0o600)
    key=tmp_path/"access"
    key.write_text("test-inbound-placeholder-"+("x"*32))
    key.chmod(0o600)
    state=tmp_path/"state"
    private_directory(state)
    return Settings("test@example.invalid",1001,token,state,access_token_file=key,
                    room_sensor=1101,flow_sensor=1102,dhw_sensor=1103,
                    heat_circuit=1201,dhw_circuit=1202,power_sensor=1104,
                    schedule_mode=1301,off_mode=1302,verify_interval_s=.2,verify_attempts=1)

@pytest.fixture
def writers(settings):
    return replace(settings,mode="control",allow_heat_target=True,
                   allow_dhw_target=True,allow_heat_modes=True)

def heating_fixture(*, mode=False):
    return {"id":1001,"online":True,"state":{"name":"online"},
            "sensors":[{"id":1101,"type":"temperature","status":"ok","value":22.1},
                       {"id":1102,"type":"temperature","status":"ok","value":49.5},
                       {"id":1103,"type":"temperature","status":"ok","value":36},
                       {"id":1104,"name":"Контроль напряжения питания","status":"ok","triggered":False}],
            "circuits":[{"id":1201,"type":"consumer","status":"ok","current_mode":1301 if mode else None,
                         "min":30,"max":60,"step":1,"target_temp":50,"work_mode":"on_request",
                         "is_off":False,"in_summer_mode":False,"time_left":0},
                        {"id":1202,"type":"dhw","status":"ok","current_mode":None,
                         "min":35,"max":50,"step":1,"target_temp":40,"work_mode":"on_request",
                         "is_off":False,"in_summer_mode":False,"time_left":0},
                        {"id":1203,"type":"consumer","status":"ok","target_temp":45}],
            "modes":[{"id":1301,"can_be_applied":[1201],"applied":[1201] if mode else [],"timer":0},
                     {"id":1302,"can_be_applied":[1201],"applied":[],"timer":0}]}

class Cabinet:
    def __init__(self,mode=False):
        self.data=heating_fixture(mode=mode)
        self.writes=[]
        self.down=False

    def state(self):
        if self.down:
            raise OSError()
        return copy.deepcopy(self.data)

    def write(self,p):
        self.writes.append(p)
        if p["operation"] in ("heating.schedule","heating.off"):
            on=p["operation"]=="heating.schedule"
            self.data["circuits"][0].update(current_mode=p["requested"],is_off=not on)
            for m in self.data["modes"]:
                m["applied"]=[1201] if p["requested"]==m["id"] else []
        else:
            c=next(x for x in self.data["circuits"] if p["circuit"]==x["id"])
            c["target_temp"]=p["requested"]

@pytest.fixture
def cabinet():
    return Cabinet()
