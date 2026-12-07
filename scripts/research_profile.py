# /// script
# requires-python = ">=3.11"
# dependencies = ["keyring>=25,<26"]
# ///
"""Local command-line client for a teacher's own research contributions."""

import argparse
from getpass import GetPassWarning, getpass
from http.client import HTTPException
import json
from pathlib import Path
import re
import ssl
import sys
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener
from uuid import uuid4
import warnings


VERSION = '0.2.0'
DEFAULT_BASE = 'https://118.196.149.115:8430'
DEVELOPMENT_CERT = Path(__file__).resolve().parent / 'certs' / 'cz-long-118-8430.pem'
CONTRIBUTIONS = '/oi/api/me/research-contributions'
INFORMATION = '/oi/api/me/information'
PROFILE = '/oi/api/me/research-profile'
PROFILE_FIELDS = (
    'bio', 'research_focus', 'homepage_url', 'scholar_url', 'github_url',
    'huggingface_url', 'orcid_url', 'dblp_url', 'openalex_url', 'other_homepages',
)
PROFILE_STAMPS = ('revision', 'base_revision', 'source_hash', 'research_version', 'editorial_revision')
KEYRING_SERVICE = 'cn.org.scion.cz-long.research-profile'
KEYRING_ACCOUNT = 'research-api'
TOKEN_PATTERN = re.compile(r'czl_sk_[A-Za-z0-9_-]{43}')
LOOPBACK = {'localhost', '127.0.0.1', '::1'}


class ClientError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def credential_store():
    try:
        if sys.platform == 'darwin':
            from keyring.backends.macOS import Keyring
            return Keyring()
        if sys.platform == 'win32':
            from keyring.backends.Windows import WinVaultKeyring
            return WinVaultKeyring()
    except ImportError:
        raise ClientError('无法加载系统凭据库，请使用 uv run --script 运行。') from None
    raise ClientError('当前版本支持 macOS 钥匙串和 Windows 凭据管理器。')


def base_url(value):
    url = urlsplit(value)
    local_http = url.scheme == 'http' and url.hostname in LOOPBACK
    if ((url.scheme != 'https' and not local_http) or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment
            or any(char.isspace() or char == '\\' for char in value)):
        raise ClientError('请使用服务的 HTTPS 地址。本机可用 localhost 的 HTTP 地址。')
    return value.rstrip('/')


def request(config, path=CONTRIBUTIONS, body=None):
    headers = {'Accept': 'application/json', 'Authorization': 'Bearer ' + config['token']}
    data = None
    if body is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps(body, ensure_ascii=False).encode('utf-8')
    query = Request(config['base_url'] + path, data=data, headers=headers)
    handlers = [NoRedirect()]
    if query.type == 'http':
        handlers.append(ProxyHandler({}))
    elif urlsplit(config['base_url']).netloc == urlsplit(DEFAULT_BASE).netloc:
        try:
            context = ssl.create_default_context(cafile=DEVELOPMENT_CERT)
        except OSError:
            raise ClientError('Skill 附带的开发机证书缺失或无效，请更新或重新安装 Skill。') from None
        handlers.append(HTTPSHandler(context=context))
    try:
        with build_opener(*handlers).open(query, timeout=20) as response:
            result = json.load(response)
    except HTTPError as error:
        with error:
            if error.code == 401:
                raise ClientError('令牌无效或已失效，请在创智龙生成新令牌后重新配置。') from None
            if 300 <= error.code < 400:
                raise ClientError('服务返回重定向，请检查配置的 HTTPS 地址和部署前缀。') from None
            try:
                detail = json.load(error).get('detail')
            except (ValueError, AttributeError):
                detail = None
            message = detail if isinstance(detail, str) else '请求失败，请检查服务状态。'
            raise ClientError(f'HTTP {error.code}，{message.replace(config["token"], "[令牌]")}') from None
    except (OSError, HTTPException):
        raise ClientError('未收到服务响应。若刚送审，请用 list 核对结果。') from None
    except ValueError:
        raise ClientError('服务未返回预期的 JSON，请检查地址和部署版本。') from None
    if not isinstance(result, dict):
        raise ClientError('服务返回的数据格式有误。')
    return result


def listing(config):
    data = request(config)
    profile = data.get('profile')
    if (not isinstance(profile, dict) or not profile.get('id') or not profile.get('name')
            or type(data.get('binding_revision')) is not int
            or not isinstance(data.get('items'), list) or not isinstance(data.get('archive'), list)):
        raise ClientError('服务未返回完整档案，请确认已部署科研资料 API。')
    if config.get('profile_id', profile['id']) != profile['id']:
        raise ClientError('服务返回的档案与配置不符，请重新配置并核对姓名。')
    return data


def configure(store, url):
    url = base_url(url)
    if not sys.stdin.isatty():
        raise ClientError('请导师在本机终端运行 configure，并按提示粘贴令牌。')
    with warnings.catch_warnings():
        warnings.simplefilter('error', GetPassWarning)
        try:
            token = getpass('粘贴创智龙 API 令牌（输入不显示）：').strip()
        except GetPassWarning:
            raise ClientError('此终端无法隐藏令牌输入。请改用本机终端。') from None
    if not TOKEN_PATTERN.fullmatch(token):
        raise ClientError('令牌格式有误，请复制创智龙生成的完整令牌。')
    config = {'base_url': url, 'token': token}
    data = listing(config)
    config['profile_id'] = data['profile']['id']
    try:
        store.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT, json.dumps(config))
    except Exception:
        raise ClientError('无法写入本机凭据库，请检查系统凭据库权限。') from None
    return connection_summary(data)


def load_config(store):
    try:
        saved = store.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
    except Exception:
        raise ClientError('无法读取本机凭据库，请检查系统凭据库权限。') from None
    if not saved:
        raise ClientError('尚未配置令牌，请导师先运行 configure。')
    try:
        config = json.loads(saved)
        config['base_url'] = base_url(config['base_url'])
        if TOKEN_PATTERN.fullmatch(config['token']) and config['profile_id']:
            return config
    except (KeyError, TypeError, ValueError, ClientError):
        pass
    raise ClientError('本机令牌配置有误，请重新运行 configure。')


def connection_summary(data):
    return {'profile': data['profile'], 'binding_revision': data['binding_revision'],
            'archived_count': len(data['archive']), 'record_count': len(data['items'])}


def record_for(data, item_id):
    for item in data['items']:
        if item['id'] == item_id:
            return item
    for item in data['archive']:
        if item['id'] == item_id:
            linked = [row for row in data['items'] if row.get('archive_id') == item['source_id']]
            if len(linked) > 1:
                raise ClientError('该档案成果有多条关联记录，请核对后指定要编辑的记录 ID。')
            return linked[0] if linked else item
    raise ClientError('没有找到该成果 ID，请重新查询。')


def submission_item(data, change):
    if not isinstance(change, dict) or change.keys() - {'id', 'kind', 'fields'}:
        raise ClientError('每条成果只接受 id、kind 和 fields。')
    patch = change.get('fields')
    if not isinstance(patch, dict) or not patch or not all(isinstance(value, str) for value in patch.values()):
        raise ClientError('请提供至少一个要修改的字段，字段值须为字符串。')
    if 'id' in change:
        item = record_for(data, change['id'])
    else:
        item = {'id': str(uuid4()), 'kind': change.get('kind'), 'revision': 0, 'fields': {}}
    if item['kind'] not in {'paper', 'project'} or change.get('kind', item['kind']) != item['kind']:
        raise ClientError('请核对成果类型，kind 须为 paper 或 project。')
    if item.get('status') == 'pending':
        raise ClientError('这条成果正在审核，请等审核结束后再修改。')
    fields = {**item['fields'], **{field: value.strip() for field, value in patch.items()}}
    payload = {'id': item['id'], 'kind': item['kind'], 'revision': item['revision'], 'fields': fields}
    if item.get('source_id'):
        payload['source_id'] = item['source_id']
    return payload, item['fields']


def plan_submit(config, data, change):
    changes = change['items'] if change.keys() == {'items'} else [change]
    if not isinstance(changes, list) or not changes:
        raise ClientError('请提供至少一条要送审的成果。')
    items, before = [], {}
    for change in changes:
        item, original = submission_item(data, change)
        if item['id'] in before:
            raise ClientError('同一成果出现多次，请合并改动后重新预览。')
        before[item['id']] = original
        items.append(item)
    return {'action': 'submit', 'base_url': config['base_url'], 'profile': data['profile'],
            'before': before,
            'request': {'operation_id': str(uuid4()), 'binding_revision': data['binding_revision'], 'items': items}}


def submit_plan(config, plan):
    profile = plan.get('profile')
    if (plan.get('action') != 'submit' or not isinstance(plan.get('request'), dict)
            or not isinstance(profile, dict)):
        raise ClientError('请传入完整的送审计划。')
    if plan.get('base_url') != config['base_url'] or profile.get('id') != config['profile_id']:
        raise ClientError('当前配置与计划的服务或档案不同，请重新生成计划并确认。')
    payload = plan['request']
    binding_revision = payload['binding_revision']
    item_ids = {item['id'] for item in payload['items']}
    current = listing(config)
    if current['binding_revision'] != binding_revision:
        raise ClientError('关联档案已变化，请重新预览并确认。')
    if any(item['status'] == 'draft' and item['id'] not in item_ids for item in current['items']):
        raise ClientError('网页还有本次未确认的待提交草稿。请先到「我的科研资料」处理，再重新预览送审。')
    saved_items = [
        request(config, body={**item, 'binding_revision': binding_revision})
        for item in payload['items']
    ]
    result = request(config, CONTRIBUTIONS + '/submit', body={
        'operation_id': payload['operation_id'], 'binding_revision': binding_revision,
        'items': [{'id': item['id'], 'revision': item['revision']} for item in saved_items],
    })
    submitted = [item for item in result['items'] if item['id'] in item_ids and item.get('submission_id')]
    if len(submitted) != len(item_ids):
        raise ClientError('服务未返回送审编号，请用 list 核对结果。')
    return {'items': submitted}


def application_document(config):
    """Read the verified application shown in 身份信息申请, not the people archive."""
    data = request(config, INFORMATION)
    linked = data.get('linked_person') or {}
    fields = data.get('fields') if isinstance(data.get('fields'), dict) else {}
    profile = {'id': linked.get('id') or '', 'name': linked.get('display_name') or fields.get('name') or ''}
    if not profile['id'] or not profile['name'] or type(data.get('binding_revision')) is not int:
        raise ClientError('服务未返回完整的个人资料，请确认已部署个人资料接口。')
    if config.get('profile_id', profile['id']) != profile['id']:
        raise ClientError('服务返回的档案与配置不符，请重新配置并核对姓名。')
    shown = {key: fields[key] if isinstance(fields.get(key), str) else '' for key in PROFILE_FIELDS}
    return {'profile': profile, 'binding_revision': data['binding_revision'],
            'status': data.get('status') if isinstance(data.get('status'), str) else '',
            'fields': shown}


def profile_document(config):
    data = request(config, PROFILE)
    profile = data.get('profile')
    fields = data.get('fields')
    if (not isinstance(profile, dict) or not profile.get('id') or not profile.get('name')
            or type(data.get('binding_revision')) is not int or not isinstance(fields, dict)
            or any(key not in data for key in PROFILE_STAMPS)
            or any(not isinstance(fields.get(key, ''), str) for key in PROFILE_FIELDS)):
        raise ClientError('服务未返回完整的个人资料，请确认已部署个人资料接口。')
    if config.get('profile_id', profile['id']) != profile['id']:
        raise ClientError('服务返回的档案与配置不符，请重新配置并核对姓名。')
    return data


def plan_profile(config, current, change):
    if not isinstance(change, dict) or set(change) != {'fields'}:
        raise ClientError('个人资料只接受 fields。')
    patch = change['fields']
    if not isinstance(patch, dict) or not patch or not all(isinstance(value, str) for value in patch.values()):
        raise ClientError('请提供至少一个要修改的字段，字段值须为字符串。')
    if set(patch) - set(PROFILE_FIELDS):
        raise ClientError('个人资料只接受简介、研究方向和主页链接。')
    before, after = {}, {}
    for field, value in patch.items():
        value = value.strip()
        if value != current['fields'].get(field, ''):
            before[field] = current['fields'].get(field, '')
            after[field] = value
    if not after:
        raise ClientError('这些字段与当前资料相同。')
    return {'action': 'submit-profile', 'base_url': config['base_url'], 'profile': current['profile'],
            'binding_revision': current['binding_revision'], 'before': before, 'after': after,
            'request': {'fields': after, 'operation_id': str(uuid4()),
                        **{key: current[key] for key in PROFILE_STAMPS}}}


def submit_profile(config, plan):
    profile = plan.get('profile')
    payload = plan.get('request')
    if (plan.get('action') != 'submit-profile' or not isinstance(payload, dict)
            or not isinstance(profile, dict) or set(payload) != {'fields', 'operation_id', *PROFILE_STAMPS}):
        raise ClientError('请传入完整的个人资料预览。')
    if plan.get('base_url') != config['base_url'] or profile.get('id') != config['profile_id']:
        raise ClientError('当前配置与计划的服务或档案不同，请重新生成计划并确认。')
    current = profile_document(config)
    if current['binding_revision'] != plan.get('binding_revision'):
        raise ClientError('关联档案已变化，请重新预览并确认。')
    return request(config, PROFILE, body=payload)


def read_input(path):
    try:
        content = sys.stdin.buffer.read() if path == '-' else Path(path).read_bytes()
        data = json.loads(content)
    except (OSError, ValueError):
        raise ClientError('无法读取 JSON，请提供 UTF-8 JSON 文件或通过标准输入传入。') from None
    if not isinstance(data, dict):
        raise ClientError('请输入 JSON 对象。')
    return data


def main():
    parser = argparse.ArgumentParser(description='维护创智龙本人论文、项目和个人资料')
    parser.add_argument('--version', action='version', version=f'sii-long-profile {VERSION}',
                        help='显示本机安装的 Skill 版本')
    commands = parser.add_subparsers(dest='command', required=True)
    setup = commands.add_parser('configure', help='在终端配置令牌并核对档案')
    setup.add_argument('--base-url', default=DEFAULT_BASE)
    commands.add_parser('check', help='核对令牌关联的档案')
    commands.add_parser('list', help='读取本人档案和成果审核状态')
    commands.add_parser('profile', help='读取本人简介、研究方向和主页链接')
    for command, help_text in (('prepare-submit', '整理成果字段，生成送审预览'),
                               ('submit', '提交已确认的成果送审'),
                               ('prepare-profile', '整理个人资料字段，生成保存预览'),
                               ('submit-profile', '保存已确认的个人资料')):
        commands.add_parser(command, help=help_text).add_argument('input', nargs='?', default='-')
    args = parser.parse_args()
    try:
        store = credential_store()
        if args.command == 'configure':
            result = configure(store, args.base_url)
        else:
            config = load_config(store)
            if args.command == 'submit':
                result = submit_plan(config, read_input(args.input))
            elif args.command == 'submit-profile':
                result = submit_profile(config, read_input(args.input))
            elif args.command == 'profile':
                result = application_document(config)
            elif args.command == 'prepare-profile':
                current = profile_document(config)
                result = plan_profile(config, current, read_input(args.input))
            else:
                data = listing(config)
                if args.command == 'check':
                    result = connection_summary(data)
                elif args.command == 'prepare-submit':
                    result = plan_submit(config, data, read_input(args.input))
                else:
                    result = data
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ClientError, ValueError, EOFError, KeyboardInterrupt) as error:
        print(str(error) if isinstance(error, ClientError) else '配置或操作已取消，或输入格式有误。', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
