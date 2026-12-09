"""Pluto's Alexa relay for AWS Lambda: Home Assistant's Smart Home skill bridge plus a mailbox.

Based on the function Home Assistant documents for its Alexa Smart Home skill (Alexa -> this
function -> https://<your HA>/api/alexa/smart_home). Added: when Home Assistant cannot be reached
(the Pi is off) a *scene activation* is kept in the mailbox instead of failing, and Pluto fetches
it from the Function URL when the Pi starts.

Environment variables: BASE_URL (https://name.duckdns.org, no trailing /), MAILBOX_KEY (a word),
optional NOT_VERIFY_SSL=True, DEBUG=True.
"""
import json
import re
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request

_debug = bool(os.environ.get('DEBUG'))
_logger = logging.getLogger('HomeAssistant-SmartHome')
_logger.setLevel(logging.DEBUG if _debug else logging.INFO)

MAIL = '/tmp/pluto_mailbox.json'  # survives while the function stays warm; see README note
MAX_AGE = 6 * 3600


def _mail_read():
    try:
        with open(MAIL) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _mail_write(entry):
    with open(MAIL, 'w') as handle:
        json.dump(entry, handle)


def _function_url(event, context):
    """Pluto polling the mailbox over the Function URL: GET /take?key=...&max_age=..."""
    params = event.get('queryStringParameters') or {}
    if params.get('key') != os.environ.get('MAILBOX_KEY', ''):
        return {'statusCode': 403, 'body': 'no'}
    path = (event.get('rawPath') or '/').rstrip('/')
    if path.endswith('/put'):
        _mail_write({'say': (params.get('say') or '')[:100], 'at': time.time()})
        return {'statusCode': 200, 'body': 'ok'}
    entry = _mail_read()
    if not entry:
        return {'statusCode': 200, 'body': ''}
    try:
        os.remove(MAIL)
    except OSError:
        pass
    max_age = float(params.get('max_age') or MAX_AGE)
    return {'statusCode': 200, 'body': '' if time.time() - entry['at'] > max_age else entry['say']}


def _scene_sentence(event):
    """'turn on <scene name>' when Alexa is activating one of Pluto's scenes (the HA scripts)."""
    directive = event.get('directive') or {}
    header = directive.get('header') or {}
    if header.get('namespace') == 'Alexa.SceneController' and header.get('name') == 'Activate':
        endpoint = directive.get('endpoint') or {}
        name = (endpoint.get('cookie') or {}).get('friendlyName') or endpoint.get('endpointId', '')
        return 'turn on {}'.format(name.replace('script#', '').replace('_', ' ').replace('pluto ', ''))
    return ''


REPROMPT = 'Anything else to watch?'


MOOD_QUESTION = 'What genre or mood are you feeling like?'
MOOD_EXAMPLES = 'Say a genre or a mood - comedy, something scary, feel-good - or surprise me.'
SURPRISE_WORDS = ('surprise', 'anything', 'any', 'whatever', 'dealer', 'random', 'don t mind', "don't mind", 'you pick', 'you choose')


def _speak(text, end=True, attributes=None, reprompt=None):
    """An Alexa reply; `end=False` keeps the skill listening so the next sentence needs no "ask Pluto Player".
    `attributes` ride along in the session (what the next answer is for)."""
    response = {'outputSpeech': {'type': 'PlainText', 'text': text}, 'shouldEndSession': end}
    if not end:
        response['reprompt'] = {'outputSpeech': {'type': 'PlainText', 'text': reprompt or REPROMPT}}
    reply = {'version': '1.0', 'response': response}
    if attributes:
        reply['sessionAttributes'] = attributes
    return reply


def _content_of(words):
    """'movies' / 'shows' from what the viewer said, '' when neither."""
    words = (words or '').lower()
    if 'movie' in words or 'film' in words:
        return 'movies'
    if 'show' in words or 'series' in words or 'tv' in words:
        return 'shows'
    return ''


def _slot(intent, name):
    return (((intent.get('slots') or {}).get(name) or {}).get('value') or '').strip()


def _mood_sentence(mood, content):
    """Pluto's sentence for a mood answer: "find me a scary movie"; surprise -> "find me any show"
    (Pluto's "any" is its surprise-me: a title it has not picked lately)."""
    mood = (mood or '').lower().strip()
    if not mood or any(word in mood for word in SURPRISE_WORDS):
        mood = 'any'
    mood = re.sub(r'^(something|anything|a bit|kind of|sort of)\s+', '', mood)
    return 'find me a {} {}'.format(mood, 'movie' if content == 'movies' else 'show')


def _ask_mood(content):
    return _speak(MOOD_QUESTION, end=False, attributes={'awaiting': 'mood', 'content': content or 'shows'},
                  reprompt=MOOD_EXAMPLES)


def _answer_mood(mood, content):
    sent = _say_to_pluto(_mood_sentence(mood, content))
    what = 'movie' if content == 'movies' else 'show'
    if 'any' in _mood_sentence(mood, content).split():
        return _speak('Surprise coming up - one {} you have not seen lately.'.format(what) if sent
                      else 'The TV is off; a {} will start when it is back on.'.format(what), end=True)
    return _speak('Playing a {} {}.'.format(mood, what) if sent
                  else 'The TV is off; a {} {} will start when it is back on.'.format(mood, what), end=True)


def _say_to_pluto(sentence):
    """Custom skill ("Alexa, open Pluto Player" / "ask Pluto Player to play Bluey"): hand the sentence to HA's script.pluto_voice.
    When the Pi is off it waits in the mailbox like a scene does."""
    base_url = os.environ.get('BASE_URL', '').strip('/')
    token = os.environ.get('LONG_LIVED_ACCESS_TOKEN', '')
    request = urllib.request.Request(
        '{}/api/services/script/pluto_voice'.format(base_url), data=json.dumps({'say': sentence}).encode('utf-8'),
        headers={'Authorization': 'Bearer {}'.format(token), 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read()
        return True
    except (urllib.error.URLError, OSError) as error:
        _logger.info('Pi off (%s) - kept in the mailbox: %s', error, sentence)
        _mail_write({'say': sentence, 'at': time.time()})
        return False


def _custom_skill(event):
    request = event.get('request') or {}
    kind = request.get('type')
    if kind == 'LaunchRequest':
        return _speak('Pluto here. What would you like to watch?', end=False)
    if kind != 'IntentRequest':
        return {'version': '1.0', 'response': {'shouldEndSession': True}}
    intent = request.get('intent') or {}
    name = intent.get('name', '')
    session = (event.get('session') or {}).get('attributes') or {}
    awaiting_mood = session.get('awaiting') == 'mood'
    if name in ('AMAZON.StopIntent', 'AMAZON.CancelIntent', 'AMAZON.NavigateHomeIntent'):
        return _speak('OK')
    if name == 'AMAZON.HelpIntent':
        return _speak('Say the name of a show or movie, like: I want to watch Bluey. Or: I want to watch a movie, '
                      'and I will ask what you are in the mood for.', end=False)
    if name == 'AMAZON.FallbackIntent':
        if awaiting_mood:
            return _speak(MOOD_EXAMPLES, end=False, attributes=session, reprompt=MOOD_EXAMPLES)
        return _speak('I did not catch a title. Which show or movie?', end=False)
    if name == 'FindMeIntent':
        what = _slot(intent, 'what')
        mood = _slot(intent, 'mood')
        if mood:
            return _answer_mood(mood, _content_of(what) or 'shows')
        return _ask_mood(_content_of(what))
    if name == 'MoodIntent':
        mood = _slot(intent, 'mood') or 'surprise me'
        return _answer_mood(mood, session.get('content') or _content_of(_slot(intent, 'what')) or 'shows')
    title = _slot(intent, 'title')
    if awaiting_mood and title:
        return _answer_mood(title, session.get('content') or 'shows')
    if title and _content_of(title) and len(title.split()) <= 3 and title.lower().strip('a ') in (
            'movie', 'film', 'show', 'tv show', 'series', 'tv series', 'something'):
        return _ask_mood(_content_of(title))
    if not title:
        return _speak('Which show or movie?', end=False)
    sent = _say_to_pluto('play {}'.format(title))
    return _speak('Playing {}.'.format(title) if sent else 'The TV is off; {} will start when it is back on.'.format(title),
                  end=False)


VIDEO_ENDPOINT = 'pluto-tv'
_TITLE_ENTITIES = ('Video', 'Franchise', 'Episode', 'Season')


def _video_skill_token(scope):
    """The Video skill account-links through Login with Amazon, whose tokens start "Atza|"; the
    Smart Home skill links to Home Assistant (JWT). Same Lambda, told apart by the token."""
    return str((scope or {}).get('token') or '').startswith('Atza|')


def _video_sentence(payload):
    """Pluto's sentence for a SearchAndPlay / SearchAndDisplayResults payload: the title Alexa
    resolved ("I want to watch Bluey" -> Video "Bluey"), a channel, a sport, or the raw words."""
    entities = payload.get('entities') or []
    by_type = {}
    for entity in entities:
        by_type.setdefault(entity.get('type'), entity.get('value', ''))
    for kind in _TITLE_ENTITIES:
        if by_type.get(kind):
            return 'i want to watch {}'.format(by_type[kind])
    if by_type.get('Channel'):
        return 'play {}'.format(by_type['Channel'])
    if by_type.get('SportsTeam') or by_type.get('League') or by_type.get('Sport'):
        return 'search for {}'.format(by_type.get('SportsTeam') or by_type.get('League') or by_type.get('Sport'))
    if by_type.get('Genre') or by_type.get('MediaType'):
        # "Alexa, play a comedy" / "a scary movie": one title in that genre, a different one each time.
        # A bare "a movie" / "a show" lets Pluto ask the genre-or-mood question on the TV, since a
        # video skill cannot ask back.
        content = _content_of(by_type.get('MediaType', '')) or 'shows'
        return _mood_sentence(by_type.get('Genre', ''), content) if by_type.get('Genre') else (
            'find me a movie' if content == 'movies' else 'find me a show')
    words = (payload.get('searchText') or {}).get('transcribed', '')
    return 'i want to watch {}'.format(words) if words else ''


def _video_skill(event):
    """Alexa Video Skill: bare "Alexa, I want to watch Bluey" / "play Bluey" / "watch Bluey" with no skill
    name. Discovery offers one TV ("Pluto"); search directives become Pluto sentences via HA."""
    import uuid
    directive = event['directive']
    header = directive['header']
    reply_header = {'namespace': 'Alexa', 'name': 'Response', 'payloadVersion': '3',
                    'messageId': str(uuid.uuid4()), 'correlationToken': header.get('correlationToken')}
    if header['namespace'] == 'Alexa.Authorization':
        return {'event': {'header': dict(reply_header, namespace='Alexa.Authorization', name='AcceptGrant.Response'),
                          'payload': {}}}
    if header['namespace'] == 'Alexa.Discovery':
        endpoint = {
            'endpointId': VIDEO_ENDPOINT, 'manufacturerName': 'Pluto', 'description': 'Pluto on the Raspberry Pi',
            'friendlyName': 'Pluto', 'displayCategories': ['TV'],
            'capabilities': [
                {'type': 'AlexaInterface', 'interface': 'Alexa.RemoteVideoPlayer', 'version': '3.1', 'properties': {},
                 'configurations': {'operations': ['SearchAndPlay', 'SearchAndDisplayResults'],
                                    'catalogs': [{'type': 'VIDEO_PUBLIC_CATALOG_IDENTIFIER', 'sourceId': 'imdb'}]}},
                {'type': 'AlexaInterface', 'interface': 'Alexa.PlaybackController', 'version': '3',
                 'supportedOperations': ['Play', 'Pause', 'Stop']},
                {'type': 'AlexaInterface', 'interface': 'Alexa.PowerController', 'version': '3',
                 'properties': {'supported': [{'name': 'powerState'}], 'proactivelyReported': False,
                                'retrievable': False}},
                {'type': 'AlexaInterface', 'interface': 'Alexa', 'version': '3'},
            ]}
        return {'event': {'header': dict(reply_header, namespace='Alexa.Discovery', name='Discover.Response'),
                          'payload': {'endpoints': [endpoint]}}}
    sentence = ''
    if header['namespace'] == 'Alexa.RemoteVideoPlayer':
        sentence = _video_sentence(directive.get('payload') or {})
    elif header['namespace'] == 'Alexa.PlaybackController':
        sentence = {'Play': 'play', 'Pause': 'pause', 'Stop': 'stop'}.get(header['name'], '')
    elif header['namespace'] == 'Alexa.PowerController':
        sentence = 'turn on the tv' if header['name'] == 'TurnOn' else 'turn off the tv'
    if sentence:
        _say_to_pluto(sentence)
    return {'event': {'header': reply_header, 'endpoint': {'endpointId': VIDEO_ENDPOINT}, 'payload': {}},
            'context': {}}


def lambda_handler(event, context):
    if 'requestContext' in event and 'directive' not in event:
        return _function_url(event, context)
    if 'request' in event and 'directive' not in event:
        return _custom_skill(event)
    directive_ = event.get('directive') or {}
    scope_ = (directive_.get('endpoint') or {}).get('scope') or (directive_.get('payload') or {}).get('scope') \
        or ((directive_.get('payload') or {}).get('grantee'))
    if _video_skill_token(scope_):
        return _video_skill(event)

    _logger.debug('Event: %s', event)
    base_url = os.environ.get('BASE_URL')
    assert base_url is not None, 'Please set BASE_URL environment variable'
    base_url = base_url.strip('/')

    directive = event.get('directive')
    assert directive is not None, 'Malformatted request - missing directive'
    assert directive.get('header', {}).get('payloadVersion') == '3', 'Only support payloadVersion == 3'

    scope = directive.get('endpoint', {}).get('scope')
    if scope is None:
        scope = directive.get('payload', {}).get('grantee')
    if scope is None:
        scope = directive.get('payload', {}).get('scope')
    assert scope is not None, 'Malformatted request - missing endpoint.scope'
    assert scope.get('type') == 'BearerToken', 'Only support BearerToken'

    token = scope.get('token')
    if token is None and _debug:
        token = os.environ.get('LONG_LIVED_ACCESS_TOKEN')

    verify_ssl = not bool(os.environ.get('NOT_VERIFY_SSL'))
    request = urllib.request.Request(
        '{}/api/alexa/smart_home'.format(base_url), data=json.dumps(event).encode('utf-8'),
        headers={'Authorization': 'Bearer {}'.format(token), 'Content-Type': 'application/json'})
    context_ = None
    if not verify_ssl:
        import ssl
        context_ = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(request, timeout=10, context=context_) as response:
            body = response.read().decode('utf-8')
            _logger.debug('Response: %s', body)
            return json.loads(body) if body else None
    except urllib.error.HTTPError as error:
        body = error.read().decode('utf-8', 'ignore')
        if error.code in (401, 403):
            return {'event': {'payload': {'type': 'INVALID_AUTHORIZATION_CREDENTIAL', 'message': body}}}
        return {'event': {'payload': {'type': 'INTERNAL_ERROR', 'message': body}}}
    except (urllib.error.URLError, OSError) as error:
        # Home Assistant unreachable: the Pi is off. Keep a scene activation for Pluto's start-up.
        sentence = _scene_sentence(event)
        if sentence:
            _mail_write({'say': sentence, 'at': time.time()})
            _logger.info('Pi off - kept in the mailbox: %s', sentence)
            header = dict(directive['header'], namespace='Alexa', name='Response')
            return {'event': {'header': header, 'endpoint': directive.get('endpoint', {}), 'payload': {}},
                    'context': {}}
        return {'event': {'payload': {'type': 'ENDPOINT_UNREACHABLE', 'message': str(error)}}}
