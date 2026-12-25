"""Administrator's Jinja2 template of user_data ([METADATA]
user-data-template).

The template replaces the built-in cloud-config render of the engine data
(not the payload ISO, not Ignition). It runs in a SandboxedEnvironment with
StrictUndefined; its context:

  vm             datasource.model.VmData
  cloud_config   dict: the YAML part of the built-in render (password
                 included only inside the root password window)
  custom_script  str: the VM's custom script, '' if none
  root_password  str or None, by the root password rules

and the filter to_yaml (the YAML dump the built-in render uses). Output that
is empty or white space means "no user_data" (404). An error raises
RenderError naming the template, never a context value. The file is read
again when it changes.
"""

import os
import threading

import jinja2
import jinja2.sandbox
import yaml

from . import RenderError


def to_yaml(value):
    return yaml.safe_dump(value, default_flow_style=False, allow_unicode=True)


class UserDataTemplate(object):
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._stamp = None
        self._template = None
        self._env = jinja2.sandbox.SandboxedEnvironment(
            undefined=jinja2.StrictUndefined,
            autoescape=False,
        )
        self._env.filters['to_yaml'] = to_yaml

    def _error(self, what):
        return RenderError('user-data template %s: %s' % (self.path, what))

    def _load(self):
        try:
            st = os.stat(self.path)
            stamp = (st.st_mtime, st.st_size)
            with self._lock:
                if stamp == self._stamp:
                    return self._template
            with open(self.path) as f:
                source = f.read()
        except (IOError, OSError) as e:
            raise self._error(e.strerror or type(e).__name__)
        try:
            template = self._env.from_string(source)
        except jinja2.TemplateSyntaxError as e:
            raise self._error('line %s: %s' % (e.lineno, e.message))
        with self._lock:
            self._stamp = stamp
            self._template = template
        return template

    def render(self, vm, cloud_config, custom_script, root_password):
        """The user_data text, None if it is empty."""
        template = self._load()
        try:
            text = template.render(
                vm=vm,
                cloud_config=cloud_config,
                custom_script=custom_script or '',
                root_password=root_password,
            )
        except jinja2.UndefinedError as e:
            # Names the missing variable or attribute, not values.
            raise self._error(e.message)
        except Exception as e:  # pylint: disable=broad-except
            raise self._error(type(e).__name__)
        if not text.strip():
            return None
        return text
