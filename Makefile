# ovirt-ovn-metadata-agent: source tarball, RPM, installation.
#
#   make dist      ovirt-ovn-metadata-agent-<version>.tar.gz with the spec
#   make srpm      source RPM in tmp.repos/SRPMS
#   make rpm       binary RPM in tmp.repos/RPMS (on an EL host or container)
#   make install   install into DESTDIR (used by the spec)
#   make check     tox: flake8, pylint, black, unit tests
#
# The version is __version__ of ovirt_ovn_metadata_agent/__init__.py.
# PACKAGE_RPM_RELEASE and RELEASE_SUFFIX give the RPM release: CI sets
# them from the git tag (v<version>-<release>) or to a snapshot suffix.

NAME = ovirt-ovn-metadata-agent
VERSION := $(shell sed -n "s/^__version__ = '\(.*\)'/\1/p" ovirt_ovn_metadata_agent/__init__.py)
PACKAGE_RPM_RELEASE ?= 0
RELEASE_SUFFIX ?=

DIST_DIR = $(NAME)-$(VERSION)
DIST_FILE = $(NAME)-$(VERSION).tar.gz
DIST_FILES = ovirt_ovn_metadata_agent vdsm_hooks etc packaging Makefile \
	README.md LICENSE requirements.txt setup.py MANIFEST.in
TMPREPOS = tmp.repos
RPMBUILD_ARGS = --define="_topdir $(CURDIR)/$(TMPREPOS)"
RPMBUILD_ARGS += $(if $(RELEASE_SUFFIX),--define="release_suffix $(RELEASE_SUFFIX)")

# The agent and the vdsm hook (which imports the agent package) run on the
# system python3.
PYTHON ?= python3
SITELIB ?= $(shell $(PYTHON) -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')
BINDIR ?= /usr/bin
LIBEXECDIR ?= /usr/libexec
SYSCONFDIR ?= /etc
UNITDIR ?= /usr/lib/systemd/system
TMPFILESDIR ?= /usr/lib/tmpfiles.d
SYSUSERSDIR ?= /usr/lib/sysusers.d
PKGLIBDIR ?= /usr/lib/$(NAME)
CONFDIR = $(SYSCONFDIR)/$(NAME)
HOOKDIR = $(LIBEXECDIR)/vdsm/hooks/before_vm_start
# Drop-in directories of the administrator (/etc) and of packages of host
# services (/usr/lib), see README.md.
DROPIN_DIRS = vendor-data.d vendor-targets.d ec2-meta.d

.PHONY: all dist srpm rpm install check clean

all: dist

dist:
	@test -n "$(VERSION)" || { echo 'no __version__' >&2; exit 1; }
	rm -rf build
	mkdir -p build/$(DIST_DIR)
	tar --exclude=__pycache__ --exclude='*.pyc' -cf - $(DIST_FILES) \
		| tar -xf - -C build/$(DIST_DIR)
	sed \
		-e 's/@VERSION@/$(VERSION)/' \
		-e 's/@PACKAGE_RPM_RELEASE@/$(PACKAGE_RPM_RELEASE)/' \
		$(NAME).spec.in > build/$(DIST_DIR)/$(NAME).spec
	tar -czf $(DIST_FILE) -C build $(DIST_DIR)
	rm -rf build

srpm: dist
	rm -rf $(TMPREPOS)
	mkdir -p $(TMPREPOS)/SPECS $(TMPREPOS)/RPMS $(TMPREPOS)/SRPMS $(TMPREPOS)/SOURCES
	rpmbuild $(RPMBUILD_ARGS) -ts $(DIST_FILE)

rpm: srpm
	rpmbuild $(RPMBUILD_ARGS) --rebuild $(TMPREPOS)/SRPMS/*.src.rpm

install:
	@test -n "$(SITELIB)" || { echo 'no SITELIB' >&2; exit 1; }
	find ovirt_ovn_metadata_agent -name '*.py' -o -name '*.j2' | while read -r f; do \
		install -m 0644 -p -D "$$f" "$(DESTDIR)$(SITELIB)/$$f" || exit 1; \
	done
	install -d -m 0755 $(DESTDIR)$(BINDIR)
	printf '#!%s\nimport sys\n\nfrom ovirt_ovn_metadata_agent.__main__ import main\n\nsys.exit(main())\n' \
		"$(PYTHON)" > $(DESTDIR)$(BINDIR)/$(NAME)
	chmod 0755 $(DESTDIR)$(BINDIR)/$(NAME)
	install -d -m 0755 $(DESTDIR)$(HOOKDIR)
	sed '1s|^#!.*|#!$(PYTHON)|' vdsm_hooks/ovirt_ovn_metadata_hook.py \
		> $(DESTDIR)$(HOOKDIR)/50_ovirt_ovn_metadata
	chmod 0555 $(DESTDIR)$(HOOKDIR)/50_ovirt_ovn_metadata
	install -d -m 0755 $(DESTDIR)$(CONFDIR)
	install -m 0640 -p etc/$(NAME).conf $(DESTDIR)$(CONFDIR)/$(NAME).conf
	install -d -m 0750 $(DESTDIR)$(CONFDIR)/conf.d
	for d in $(DROPIN_DIRS); do \
		install -d -m 0755 $(DESTDIR)$(CONFDIR)/$$d $(DESTDIR)$(PKGLIBDIR)/$$d || exit 1; \
	done
	install -m 0644 -p -D packaging/systemd/$(NAME).service $(DESTDIR)$(UNITDIR)/$(NAME).service
	install -m 0644 -p -D packaging/tmpfiles.d/$(NAME).conf $(DESTDIR)$(TMPFILESDIR)/$(NAME).conf
	install -m 0644 -p -D packaging/sysusers.d/$(NAME).conf $(DESTDIR)$(SYSUSERSDIR)/$(NAME).conf

check:
	tox

clean:
	rm -rf build $(TMPREPOS) $(NAME)-*.tar.gz
