FROM kelvin/base
# The build commands are executed by the gcc job (evaluator/jobs/gcc.py), this image only
# provides the compiler wrapper. It is not put on PATH here, so that it does not affect images
# and jobs based on this image.
ADD wrapper /wrapper/gcc
ADD wrapper /wrapper/cc
ADD wrapper /wrapper/g++
