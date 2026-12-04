"""Synthetic network responses for the acceptance test's child processes."""

import builtins
import io
import json
import os
import socket
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import requests
from openpyxl import Workbook

import arca_pack_calculator as arca


STUDY = Path(__file__).with_name("study.json")
LABEL_URL = "https://fixture.invalid/radarexib-label"
DOSE_QUOTE = "The fixed oral dose in this synthetic scenario is 20 mg once daily."
PACK_QUOTE = "10 mg tablets: bottle of 30 tablets."


def local_connections_only(connect):
    def guarded(sock, address):
        # Windows asyncio uses a loopback socket to wake its event loop.
        if not isinstance(address, tuple) or address[0] not in ("127.0.0.1", "::1"):
            raise AssertionError(f"Acceptance test attempted a network connection: {address}")
        return connect(sock, address)
    return guarded


def requests_response(session, method, url, **kwargs):
    target = urlsplit(url)
    if target.hostname == "clinicaltrials.gov" and target.path == "/api/v2/studies":
        payload = json.loads(STUDY.read_text(encoding="utf-8"))
    elif target.path == "/api/v2/oauth" and target.hostname == "ngw.devices.sberbank.ru":
        payload = {"access_token": "test-token"}
    elif target.hostname == "fixture.invalid" and target.path == "/chat/completions":
        fields = kwargs["json"]["response_format"]["schema"]["properties"]
        if "names" in fields:
            result = {"names": ["Энзалутамид"]}
        elif "patients" in fields:
            result = {"patients": 120, "low": 100, "high": 140,
                      "reasoning": "Synthetic estimate for acceptance testing.", "sources": []}
        elif "presentations" in fields:
            result = {"daily_dose_mg": 20, "quote": DOSE_QUOTE, "source_url": LABEL_URL,
                      "presentations": [{"strength_mg": 10, "pack_size": 30,
                                         "package_code": None, "quote": PACK_QUOTE}]}
        else:
            raise AssertionError(f"Unexpected GigaChat schema: {list(fields)}")
        payload = {"choices": [{"message": {"content": json.dumps(result)}}]}
    else:
        raise AssertionError(f"Unexpected requests call: {method} {url}")
    response = requests.Response()
    response.status_code = 200
    response.url = url
    response.encoding = "utf-8"
    response._content = json.dumps(payload).encode("utf-8")
    return response


def grls_archive():
    book = Workbook()
    book.active.append(["МНН", "Торговое наименование", "РУ"])
    book.active.append(["Энзалутамид", "Данные теста", "TEST-001"])
    xlsx = io.BytesIO()
    book.save(xlsx)
    book.close()
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as archive:
        archive.writestr("registry-Действующий.xlsx", xlsx.getvalue())
        archive.writestr("registry-Исключённый.xlsx", xlsx.getvalue())
    return result.getvalue()


class RegistryResponse(io.BytesIO):
    headers = {}

    def __init__(self, url, body):
        super().__init__(body)
        self.url = url

    def geturl(self):
        return self.url


def registry_response(request, **kwargs):
    url = request.full_url
    target = urlsplit(url)
    if target.hostname == "grls.minzdrav.gov.ru" and target.path == "/grls.aspx":
        body = b'''<button onclick="go('GetGRLS.ashx?fixture=yes')">Download</button>'''
    elif target.hostname == "grls.minzdrav.gov.ru" and target.path == "/GetGRLS.ashx":
        body = grls_archive()
    elif target.hostname == "pots.minzdrav.gov.ru":
        body = '<table><tr class="mz-register-row"><td>Энзалутамид</td></tr></table>'.encode()
    elif target.hostname == "zakupki.gov.ru":
        body = b"<html><body>No contracts in this fixture</body></html>"
    else:
        raise AssertionError(f"Unexpected registry URL: {url}")
    return RegistryResponse(url, body)


class ArcaSession:
    async def call_tool(self, tool, arguments):
        if tool == "search_medical" and "Radarexib" in arguments["query"]:
            body = json.dumps({"results": [{"sourceKey": "dailymed.spl_release",
                                            "recordId": "label", "title": "Radarexib"}]})
        elif tool == "fetch_source_record" and arguments == {"recordId": "label"}:
            body = "\n".join((LABEL_URL, DOSE_QUOTE, PACK_QUOTE))
        else:
            raise AssertionError(f"Unexpected Arca request: {tool} {arguments}")
        return SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text=body)])


async def arca_response(query, record_id, search_only, find_packages, trial_search=False,
                        fetch_trial=False, drug_name=None):
    return await arca.read_evidence(ArcaSession(), query, record_id, search_only=search_only,
                                    find_packages=find_packages, trial_search=trial_search,
                                    fetch_trial=fetch_trial, drug_name=drug_name)


def review_response(prompt):
    if os.environ.get("RADAR_TEST_NONINTERACTIVE"):
        raise AssertionError(f"Unexpected prompt in noninteractive run: {prompt}")
    if prompt.startswith("Номера строк через запятую"):
        answer = "1"
    elif prompt.startswith("Продолжить сбор?"):
        answer = "да"
    else:
        raise AssertionError(f"Unexpected interactive prompt: {prompt}")
    print(prompt + answer)
    return answer


socket.socket.connect = local_connections_only(socket.socket.connect)
socket.socket.connect_ex = local_connections_only(socket.socket.connect_ex)
requests.Session.request = requests_response
urllib.request.urlopen = registry_response
arca.query_arca = arca_response
builtins.input = review_response
