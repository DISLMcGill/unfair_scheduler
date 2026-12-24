EXTENSION = pg_sched
MODULES = pg_sched
DATA = pg_sched--1.0.sql
PROGRAM = pg_sched-cgmv
OBJS = cgmv.o
REGRESS = pg_sched

CGROUP_ROOT ?= /sys/fs/cgroup/parent
PG_GROUP ?= postgres
ifeq ($(filter /%,$(CGROUP_ROOT)),)
$(error CGROUP_ROOT must be an absolute path)
endif
PG_CPPFLAGS = -DCGROUP_ROOT='"$(CGROUP_ROOT)"'
PG_CONFIG ?= pg_config
PGXS := $(shell $(PG_CONFIG) --pgxs)
include $(PGXS)

pg_sched.o cgmv.o: cgroups.h

# PGXS uses INSTALL_PROGRAM for the helper only.
install: private INSTALL_PROGRAM += -o root -g $(PG_GROUP) -m 4750
