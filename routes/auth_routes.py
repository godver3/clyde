from flask import Blueprint, redirect, url_for, flash, render_template, request, make_response, session
from flask_login import UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
import os
import logging
from routes.onboarding_routes import get_next_onboarding_step
from routes.extensions import db, login_manager, rotate_session_id
from .utils import is_user_system_enabled
import random
import secrets
import string
import threading
import time
from collections import deque
from routes.poster_cache import load_cache, UNAVAILABLE_POSTER

auth_bp = Blueprint('auth', __name__, url_prefix='/auth')

# --- Login throttle (in memory) ---------------------------------------------
# Too many failed logins from one IP, or for one username from one IP, lock
# further attempts from that IP (429) until the oldest failures age out of the
# window. There is no username-only lock: anyone could otherwise lock the admin
# out from every address by failing ten logins for "admin".
LOGIN_MAX_FAILURES = 10
LOGIN_FAILURE_WINDOW = 15 * 60  # seconds
_login_failures = {}  # key -> deque of failure timestamps
_login_failures_lock = threading.Lock()


LOGIN_PEER_MAX_FAILURES = 50  # cap per connecting proxy/gateway, whatever it forwards

# Client addresses that logged in successfully recently. The per-peer cap never
# blocks them: behind a reverse proxy every internet client shares the proxy as
# peer, so a few attacking addresses would otherwise lock every user out, the
# admin included. Their own per-address and address+username limits still apply.
# In memory only (a restart forgets them, and the cap then applies to everyone
# until the window passes).
LOGIN_KNOWN_GOOD_TTL = 30 * 24 * 3600  # seconds
LOGIN_KNOWN_GOOD_MAX = 1000
_login_known_good = {}  # client address -> time of its last successful login


def _login_keys(username):
    """(key, limit) pairs a failed login counts against.

    ProxyFix (x_for=1) puts the client's X-Forwarded-For into remote_addr, which
    anyone can set. A peer with a public address is a direct client: count against
    its real address. A private/loopback peer is a reverse proxy or a shared
    gateway (Docker NAT, LAN): with X-Forwarded-For, count against the forwarded
    client; without it, every user behind the gateway shares that address, so only
    address+username is locked (one attacker can't lock everyone out). Either way
    the peer as a whole is capped at LOGIN_PEER_MAX_FAILURES, so cycling spoofed
    X-Forwarded-For values through a trusted peer is still bounded."""
    import ipaddress
    orig = (request.environ.get('werkzeug.proxy_fix.orig') or {}).get('REMOTE_ADDR')
    forwarded = request.remote_addr or ''
    peer = orig or forwarded
    user = str(username).strip().lower() if username else ''
    try:
        peer_ip = ipaddress.ip_address(peer)
        behind_proxy = peer_ip.is_private or peer_ip.is_loopback
    except ValueError:
        behind_proxy = False

    keys = []
    if not behind_proxy:
        keys.append((('ip', peer), LOGIN_MAX_FAILURES))
        if user:
            keys.append((('ip_user', peer, user), LOGIN_MAX_FAILURES))
        return keys
    if forwarded and forwarded != peer:
        keys.append((('ip', forwarded), LOGIN_MAX_FAILURES))
        if user:
            keys.append((('ip_user', forwarded, user), LOGIN_MAX_FAILURES))
    elif user:
        keys.append((('ip_user', peer, user), LOGIN_MAX_FAILURES))
    keys.append((('peer', peer), LOGIN_PEER_MAX_FAILURES))
    return keys


def _login_client_address():
    """The address a login is attributed to: the forwarded client behind a
    private/loopback peer, otherwise the connecting peer."""
    # ProxyFix already resolved remote_addr (forwarded client, or the peer itself).
    # Only the 'peer' cap consults this, and it exists only for private peers.
    return request.remote_addr or ''


def _known_good(address, now):
    at = _login_known_good.get(address)
    if at is None:
        return False
    if now - at > LOGIN_KNOWN_GOOD_TTL:
        del _login_known_good[address]
        return False
    return True


def _prune(key, now):
    q = _login_failures.get(key)
    if q is None:
        return None
    while q and now - q[0] > LOGIN_FAILURE_WINDOW:
        q.popleft()
    if not q:
        del _login_failures[key]
        return None
    return q


def login_throttled(username):
    now = time.time()
    with _login_failures_lock:
        known_good = _known_good(_login_client_address(), now)
        for key, limit in _login_keys(username):
            if key[0] == 'peer' and known_good:
                continue  # the shared proxy cap never locks out an address that logged in before
            q = _prune(key, now)
            if q is not None and len(q) >= limit:
                return True
    return False


def record_login_failure(username):
    now = time.time()
    with _login_failures_lock:
        for key, _limit in _login_keys(username):
            _login_failures.setdefault(key, deque()).append(now)
        if len(_login_failures) > 5000:  # bound memory under a spray of usernames
            for key in list(_login_failures):
                _prune(key, now)


def clear_login_failures(username):
    """A successful login clears that user's own address+username counter. The
    address-wide counters stay: otherwise anyone with an account could reset their
    limit by logging in to it between guesses at another account."""
    now = time.time()
    with _login_failures_lock:
        for key, _limit in _login_keys(username):
            if key[0] == 'ip_user':
                _login_failures.pop(key, None)
        address = _login_client_address()
        if address:
            _login_known_good[address] = now
            if len(_login_known_good) > LOGIN_KNOWN_GOOD_MAX:
                oldest = sorted(_login_known_good, key=_login_known_good.get)
                for old in oldest[:len(_login_known_good) - LOGIN_KNOWN_GOOD_MAX]:
                    del _login_known_good[old]


def reset_login_throttle():
    with _login_failures_lock:
        _login_failures.clear()
        _login_known_good.clear()

def create_default_admin():
    """Create default admin user if no users exist."""
    if User.query.count() == 0:
        # Check environment variables first
        username = os.environ.get('DEFAULT_ADMIN_USER', 'admin')
        password = os.environ.get('DEFAULT_ADMIN_PASSWORD', 'admin')
        skip_onboarding = os.environ.get('DISABLE_ONBOARDING', '').lower() in ('true', '1', 'yes')

        logging.info(f"Creating default admin user '{username}'")
        logging.info(f"Skip onboarding: {skip_onboarding}")

        # If no password specified, generate a random one
        generated_password = not password
        if generated_password:
            alphabet = string.ascii_letters + string.digits
            password = ''.join(secrets.choice(alphabet) for _ in range(16))
            # Logged once, only when generated: it can't be recovered any other way.
            logging.warning(f"Generated random password for default admin '{username}': {password}")
        
        hashed_password = generate_password_hash(password)
        
        default_admin = User(
            username=username,
            password=hashed_password, 
            role='admin', 
            is_default=True,
            onboarding_complete=skip_onboarding
        )
        db.session.add(default_admin)
        db.session.commit()
        
        logging.debug(f"DISABLE_ONBOARDING value: {os.environ.get('DISABLE_ONBOARDING')}")
        if skip_onboarding:
            logging.info(f"Created default admin user '{username}' with onboarding disabled")
        else:
            logging.info(f"Created default admin user '{username}' - onboarding required")

def _generate_api_token():
    return secrets.token_hex(24)

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password = db.Column(db.String(120), nullable=False)
    role = db.Column(db.String(20), nullable=False)
    is_default = db.Column(db.Boolean, default=False)
    onboarding_complete = db.Column(db.Boolean, default=False)
    # SSO/OIDC fields
    oidc_sub = db.Column(db.String(255), nullable=True, unique=True)
    oidc_provider = db.Column(db.String(50), nullable=True)
    email = db.Column(db.String(255), nullable=True)
    # API token for external access (OpenClaw, homepage widgets, etc.)
    api_token = db.Column(db.String(48), nullable=True, unique=True)


def init_db(app):
    db.init_app(app)
    with app.app_context():
        db.create_all()

@login_manager.user_loader
def load_user(user_id):
    from routes.settings_routes import is_user_system_enabled
    
    if not is_user_system_enabled():
        return None
    
    user = User.query.get(int(user_id))

    return user

@auth_bp.route('/login', methods=['GET', 'POST'])
def login():
    if not is_user_system_enabled():
        return redirect(url_for('root.root'))

    if current_user.is_authenticated:
        return redirect(url_for('root.root'))

    posters_data = []
    try:
        cache = load_cache()
        if cache:
            all_urls = [item[0] for item in cache.values() if item[0] != UNAVAILABLE_POSTER]
            if all_urls:
                random.shuffle(all_urls)
                poster_urls = all_urls[:20]

                placed_posters = []
                # Approximate aspect ratio of a poster (width / height)
                poster_aspect_ratio = 27/40 
                # Approximate viewport aspect ratio (width / height) to convert vh to vw
                viewport_aspect_ratio = 16/9 
                vh_to_vw = 1 / viewport_aspect_ratio

                for i, url in enumerate(poster_urls):
                    placed = False
                    for _ in range(100):  # Attempts to place a poster
                        # Generate attributes
                        poster_height_vh = random.uniform(30, 60)
                        poster_width_vh = poster_height_vh * poster_aspect_ratio
                        poster_width_vw = poster_width_vh * vh_to_vw
                        
                        poster_top_vh = random.uniform(-10, 90)
                        
                        animation_duration = ((poster_height_vh * poster_height_vh / 12) + 15) / 3
                        animation_delay = -random.uniform(0, 120)
                        animation_name = 'float-lr' if i % 2 != 0 else 'float-rl'
                        opacity = random.uniform(0.5, 0.8)

                        # Calculate position at t=0
                        progress = (-animation_delay / animation_duration) % 1.0

                        if animation_name == 'float-lr':
                            left_vw = -poster_width_vw + (100 + poster_width_vw) * progress
                        else: # float-rl
                            left_vw = 100 - (100 + poster_width_vw) * progress

                        new_rect = {
                            'left': left_vw, 
                            'right': left_vw + poster_width_vw, 
                            'top': poster_top_vh, 
                            'bottom': poster_top_vh + poster_height_vh
                        }

                        # Check for significant overlap with already placed posters
                        has_significant_overlap = False
                        for p in placed_posters:
                            existing_rect = p['rect']
                            
                            overlap_x = max(0, min(new_rect['right'], existing_rect['right']) - max(new_rect['left'], existing_rect['left']))
                            overlap_y = max(0, min(new_rect['bottom'], existing_rect['bottom']) - max(new_rect['top'], existing_rect['top']))
                            
                            if overlap_x > 0 and overlap_y > 0:
                                overlap_area = overlap_x * overlap_y
                                new_area = poster_width_vw * poster_height_vh
                                if overlap_area > 0.15 * new_area:
                                    has_significant_overlap = True
                                    break

                        if not has_significant_overlap:
                            style = (
                                f"top: {poster_top_vh:.2f}vh; "
                                f"height: {poster_height_vh:.2f}vh; "
                                f"opacity: {opacity:.2f}; "
                                f"animation-name: {animation_name}; "
                                f"animation-duration: {animation_duration:.2f}s; "
                                f"animation-delay: {animation_delay:.2f}s;"
                            )
                            placed_posters.append({'url': url, 'style': style, 'rect': new_rect})
                            placed = True
                            break
                    if not placed:
                        # logging.debug(f"Could not place poster for URL: {url} after 100 attempts.")
                        pass
                
                posters_data = [{'url': p['url'], 'style': p['style']} for p in placed_posters]
    except Exception as e:
        logging.error(f"Failed to load poster cache for login background: {e}")

    show_login_reminder_flag = User.query.filter_by(is_default=False).count() == 0
    
    # Check environment mode for login reminder message
    environment_mode = os.environ.get('CLI_DEBRID_ENVIRONMENT_MODE', 'full')
    if environment_mode == 'full' and show_login_reminder_flag:
        login_reminder_message = "Initial login: username admin, password admin"
    else:
        login_reminder_message = "Login using your Debridify dashboard instance information"
    
    from routes.extensions import get_root_domain
    from utilities.settings import get_setting as _get_setting
    domain = get_root_domain(request.host) if hasattr(request, 'host') else None
    sso_enabled = _get_setting('SSO', 'enabled', False)
    local_auth_disabled = sso_enabled and _get_setting('SSO', 'disable_local_auth', False)

    if request.method == 'POST' and local_auth_disabled:
        # Local login disabled — reject and redirect to SSO
        return redirect(url_for('oidc.login'))

    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        remember = bool(request.form.get('remember_me'))

        if login_throttled(username):
            logging.warning(f"Login throttled for '{username}' from {request.remote_addr}")
            flash('Too many failed login attempts. Please try again in a few minutes.', 'error')
            return make_response(render_template('login.html', show_login_reminder=show_login_reminder_flag, login_reminder_message=login_reminder_message, posters=posters_data, sso_enabled=sso_enabled, local_auth_disabled=local_auth_disabled), 429)

        user = User.query.filter_by(username=username).first()
        # Block local password login for SSO-only accounts
        if user and not user.password:
            flash('This account uses SSO login. Please use the "Sign in with SSO" button.', 'error')
            response = make_response(render_template('login.html', show_login_reminder=show_login_reminder_flag, login_reminder_message=login_reminder_message, posters=posters_data, sso_enabled=sso_enabled, local_auth_disabled=local_auth_disabled))
            response.set_cookie('session', '', expires=0, path='/', domain=domain)
            response.set_cookie('remember_token', '', expires=0, path='/', domain=domain)
            return response
        if user and check_password_hash(user.password, password):
            clear_login_failures(username)
            session.clear()
            rotate_session_id()
            session.permanent = True
            login_user(user, remember=remember)
            session.modified = True

            if not user.onboarding_complete:
                # Pick up where they left off instead of starting over at step 1.
                response = make_response(redirect(url_for('onboarding.onboarding_step', step=get_next_onboarding_step())))
            else:
                response = make_response(redirect(url_for('root.root')))

            response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
            response.headers['Pragma'] = 'no-cache'
            response.headers['Expires'] = '0'
            return response

        record_login_failure(username)
        flash('Please check your login details and try again.', 'error')
        response = make_response(render_template('login.html', show_login_reminder=show_login_reminder_flag, login_reminder_message=login_reminder_message, posters=posters_data, sso_enabled=sso_enabled, local_auth_disabled=local_auth_disabled))
        response.set_cookie('session', '', expires=0, path='/', domain=domain)
        response.set_cookie('remember_token', '', expires=0, path='/', domain=domain)
        return response

    response = make_response(render_template('login.html', show_login_reminder=show_login_reminder_flag, login_reminder_message=login_reminder_message, posters=posters_data, sso_enabled=sso_enabled, local_auth_disabled=local_auth_disabled))
    response.set_cookie('session', '', expires=0, path='/', domain=domain)
    response.set_cookie('remember_token', '', expires=0, path='/', domain=domain)
    return response

@auth_bp.route('/logout', methods=['POST'])
@login_required
def logout():
    if not is_user_system_enabled():
        return redirect(url_for('root.root'))
    
    session.clear()
    
    logout_user()
        
    response = make_response(redirect(url_for('auth.login')))
    
    from routes.extensions import get_root_domain
    domain = get_root_domain(request.host) if hasattr(request, 'host') else None
    
    response.set_cookie('session', '', expires=0, path='/', domain=domain)
    response.set_cookie('remember_token', '', expires=0, path='/', domain=domain)
    response.set_cookie('session', '', expires=0, path='/')
    response.set_cookie('remember_token', '', expires=0, path='/')
    
    response.headers['Cache-control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    
    return response

@auth_bp.route('/unauthorized')
def unauthorized():
    if current_user.is_authenticated and current_user.role == 'requester':
        flash('As a requester, you can only request content but not scrape directly. Please use the content request feature.', 'error')
        return redirect(url_for('content.index'))
    else:
        flash('You are not authorized to access this page.', 'error')
        return redirect(url_for('auth.login'))